from datetime import date, datetime, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status, UploadFile, File, Body
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.api.dependencies import get_current_user
from app.models.user import User
from app.models.meal import (
    MealPlanAssignment, MealPlanTemplate, MealTemplateItem,
    ScheduledMeal, MealSubmission, MealSubmissionPhoto, MealReview
)
from app.schemas.meal import (
    DailyMealSubmissionCreate,
    MealSubmitRequest,
    MealReviewRequest,
)

router = APIRouter()


@router.post("/daily-meal-submissions", status_code=status.HTTP_201_CREATED)
async def create_daily_meal_submission(
    payload: DailyMealSubmissionCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a user-entered daily meal draft for admin review."""
    meal_type = payload.meal_type
    title = payload.title
    description = payload.description
    meal_date = payload.meal_date
    result = await db.execute(select(MealSubmission).where(
        MealSubmission.user_id == current_user.id,
        MealSubmission.scheduled_meal_id.is_(None),
        MealSubmission.meal_date == meal_date,
        MealSubmission.meal_type == meal_type,
        MealSubmission.status == "DRAFT",
    ).order_by(MealSubmission.created_at.desc()))
    draft = result.scalars().first()
    if draft:
        draft.meal_title = title
        draft.description = description
    else:
        latest_result = await db.execute(select(MealSubmission).where(
            MealSubmission.user_id == current_user.id,
            MealSubmission.scheduled_meal_id.is_(None),
            MealSubmission.meal_date == meal_date,
            MealSubmission.meal_type == meal_type,
        ).order_by(MealSubmission.revision_no.desc()))
        latest = latest_result.scalars().first()
        draft = MealSubmission(
            user_id=current_user.id,
            scheduled_meal_id=None,
            meal_type=meal_type,
            meal_title=title,
            meal_date=meal_date,
            description=description,
            revision_no=(latest.revision_no + 1) if latest else 1,
            status="DRAFT",
        )
        db.add(draft)
    await db.commit()
    await db.refresh(draft)
    return {"id": str(draft.id), "status": draft.status}


@router.get("/daily-meal-submissions")
async def list_daily_meal_submissions(
    meal_date: date = Query(default_factory=date.today, alias="date"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(MealSubmission).where(
        MealSubmission.user_id == current_user.id,
        MealSubmission.scheduled_meal_id.is_(None),
        MealSubmission.meal_date == meal_date,
    ).order_by(MealSubmission.created_at.asc()))
    return {"submissions": [
        {
            "id": str(s.id), "title": s.meal_title, "meal_type": s.meal_type,
            "meal_date": s.meal_date.isoformat() if s.meal_date else None,
            "description": s.description, "status": s.status,
            "photos": [{"url": f"/uploads/{p.object_key}", "content_type": p.content_type} for p in s.photos],
            "review_comment": s.review.comment if s.review else None,
        }
        for s in result.scalars().all()
    ]}


@router.get("/meal-history")
async def get_meal_history(
    page: int = Query(1, ge=1),
    limit: int = Query(30, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return this user's meal submissions across all dates, newest first."""
    history_date = func.coalesce(
        MealSubmission.meal_date,
        ScheduledMeal.scheduled_date,
        func.date(MealSubmission.created_at),
    )
    count_result = await db.execute(
        select(func.count(MealSubmission.id)).where(
            MealSubmission.user_id == current_user.id,
        )
    )
    total = int(count_result.scalar() or 0)

    result = await db.execute(
        select(MealSubmission, ScheduledMeal, MealTemplateItem)
        .outerjoin(ScheduledMeal, MealSubmission.scheduled_meal_id == ScheduledMeal.id)
        .outerjoin(MealTemplateItem, ScheduledMeal.meal_template_item_id == MealTemplateItem.id)
        .options(
            selectinload(MealSubmission.photos),
            selectinload(MealSubmission.review),
        )
        .where(MealSubmission.user_id == current_user.id)
        .order_by(history_date.desc(), MealSubmission.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    rows = result.all()
    return {
        "meals": [
            {
                "id": str(submission.id),
                "date": (
                    submission.meal_date
                    or (scheduled.scheduled_date if scheduled else None)
                    or submission.created_at.date()
                ).isoformat(),
                "title": submission.meal_title or (template_item.title if template_item else "Meal"),
                "meal_type": submission.meal_type or (template_item.meal_type if template_item else "meal"),
                "status": submission.status,
                "description": submission.description,
                "photos": [
                    {"url": f"/uploads/{photo.object_key}", "content_type": photo.content_type}
                    for photo in submission.photos
                ],
                "review_comment": submission.review.comment if submission.review else None,
            }
            for submission, scheduled, template_item in rows
        ],
        "total": total,
        "page": page,
        "limit": limit,
        "has_more": page * limit < total,
    }

@router.post("/meal-submissions/{submission_id}/photos", status_code=201)
async def upload_meal_photo(
    submission_id: str,
    photo: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Store one meal photo and attach its metadata to the user's draft."""
    result = await db.execute(select(MealSubmission).where(
        MealSubmission.id == submission_id,
        MealSubmission.user_id == current_user.id,
        MealSubmission.status == "DRAFT",
    ))
    submission = result.scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="Draft submission not found.")
    photo_count_result = await db.execute(
        select(func.count(MealSubmissionPhoto.id)).where(
            MealSubmissionPhoto.submission_id == submission.id
        )
    )
    if int(photo_count_result.scalar() or 0) >= 5:
        raise HTTPException(status_code=422, detail="A meal can have at most 5 photos.")
    content_type = photo.content_type or ""
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=415, detail="Please upload an image.")
    data = await photo.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Image must be 8 MB or smaller.")
    import os
    from pathlib import Path
    from uuid import uuid4
    folder = Path("uploads") / "meal_submissions"
    folder.mkdir(parents=True, exist_ok=True)
    suffix = Path(photo.filename or "meal.jpg").suffix.lower() or ".jpg"
    filename = f"{uuid4().hex}{suffix}"
    (folder / filename).write_bytes(data)
    db.add(MealSubmissionPhoto(
        submission_id=submission.id,
        object_key=f"meal_submissions/{filename}",
        content_type=content_type,
        size_bytes=len(data),
    ))
    await db.commit()
    return {"photo_url": f"/uploads/meal_submissions/{filename}"}


@router.get("/meals/today")
async def get_meals_today(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    today = date.today()
    # Get active assignment
    assignment_result = await db.execute(
        select(MealPlanAssignment).where(
            MealPlanAssignment.user_id == current_user.id,
            MealPlanAssignment.status == "ACTIVE",
            MealPlanAssignment.start_date <= today,
        ).order_by(MealPlanAssignment.start_date.desc())
    )
    assignment = assignment_result.scalar_one_or_none()
    if not assignment:
        return {"meals": [], "message": "No meal plan assigned yet."}

    # Get today's scheduled meals
    meals_result = await db.execute(
        select(ScheduledMeal, MealTemplateItem).join(
            MealTemplateItem, ScheduledMeal.meal_template_item_id == MealTemplateItem.id
        ).where(
            ScheduledMeal.assignment_id == assignment.id,
            ScheduledMeal.scheduled_date == today,
        ).order_by(MealTemplateItem.display_order)
    )
    rows = meals_result.all()

    meals_out = []
    for scheduled, item in rows:
        # Get latest submission
        sub_result = await db.execute(
            select(MealSubmission).where(
                MealSubmission.scheduled_meal_id == scheduled.id,
                MealSubmission.user_id == current_user.id,
            ).order_by(MealSubmission.revision_no.desc())
        )
        submission = sub_result.scalar_one_or_none()

        meals_out.append({
            "id": str(scheduled.id),
            "meal_type": item.meal_type,
            "title": item.title,
            "instructions": item.instructions,
            "scheduled_date": scheduled.scheduled_date.isoformat(),
            "status": scheduled.status,
            "submission": {
                "id": str(submission.id),
                "status": submission.status,
                "revision_no": submission.revision_no,
                "submitted_at": submission.submitted_at,
                "description": submission.description,
                "photos": [
                    {"url": f"/uploads/{p.object_key}", "content_type": p.content_type}
                    for p in submission.photos
                ],
                "review": {
                    "decision": submission.review.decision,
                    "comment": submission.review.comment,
                    "reviewed_at": str(submission.review.reviewed_at),
                } if submission.review else None,
            } if submission else None,
        })

    return {
        "assignment_id": str(assignment.id),
        "day_number": (today - assignment.start_date).days + 1,
        "meals": meals_out,
    }


@router.get("/meals")
async def get_meals_by_date(
    date_str: str = Query(..., alias="date"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    target_date = date.fromisoformat(date_str)
    # Reuse today logic but for target_date
    assignment_result = await db.execute(
        select(MealPlanAssignment).where(
            MealPlanAssignment.user_id == current_user.id,
            MealPlanAssignment.status == "ACTIVE",
            MealPlanAssignment.start_date <= target_date,
        ).order_by(MealPlanAssignment.start_date.desc())
    )
    assignment = assignment_result.scalar_one_or_none()
    if not assignment:
        return {"meals": []}

    meals_result = await db.execute(
        select(ScheduledMeal, MealTemplateItem).join(
            MealTemplateItem, ScheduledMeal.meal_template_item_id == MealTemplateItem.id
        ).where(
            ScheduledMeal.assignment_id == assignment.id,
            ScheduledMeal.scheduled_date == target_date,
        )
    )
    rows = meals_result.all()
    meals_out = []
    for s, item in rows:
        sub_result = await db.execute(
            select(MealSubmission).where(
                MealSubmission.scheduled_meal_id == s.id,
                MealSubmission.user_id == current_user.id,
            ).order_by(MealSubmission.revision_no.desc())
        )
        submission = sub_result.scalar_one_or_none()
        meals_out.append({
            "id": str(s.id),
            "meal_type": item.meal_type,
            "title": item.title,
            "status": s.status,
            "submission": {
                "id": str(submission.id),
                "status": submission.status,
                "photos": [
                    {"url": f"/uploads/{p.object_key}", "content_type": p.content_type}
                    for p in submission.photos
                ],
                "review": {
                    "decision": submission.review.decision,
                    "comment": submission.review.comment,
                } if submission.review else None,
            } if submission else None,
        })
    return {"meals": meals_out}


@router.post("/meals/{scheduled_meal_id}/submissions", status_code=status.HTTP_201_CREATED)
async def create_or_get_submission(
    scheduled_meal_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get existing DRAFT or create a new draft submission."""
    # Verify ownership
    meal_result = await db.execute(
        select(ScheduledMeal).where(ScheduledMeal.id == scheduled_meal_id)
    )
    scheduled_meal = meal_result.scalar_one_or_none()
    if not scheduled_meal:
        raise HTTPException(status_code=404, detail="Scheduled meal not found.")

    # Check existing draft
    existing = await db.execute(
        select(MealSubmission).where(
            MealSubmission.scheduled_meal_id == scheduled_meal_id,
            MealSubmission.user_id == current_user.id,
            MealSubmission.status == "DRAFT",
        )
    )
    submission = existing.scalar_one_or_none()
    if submission:
        return {"id": str(submission.id), "status": submission.status, "revision_no": submission.revision_no}

    # Get latest revision number
    rev_result = await db.execute(
        select(MealSubmission).where(
            MealSubmission.scheduled_meal_id == scheduled_meal_id,
        ).order_by(MealSubmission.revision_no.desc())
    )
    latest = rev_result.scalar_one_or_none()
    next_rev = (latest.revision_no + 1) if latest else 1

    new_submission = MealSubmission(
        scheduled_meal_id=scheduled_meal_id,
        user_id=current_user.id,
        revision_no=next_rev,
        status="DRAFT",
    )
    db.add(new_submission)
    await db.commit()
    await db.refresh(new_submission)
    return {"id": str(new_submission.id), "status": "DRAFT", "revision_no": next_rev}


@router.post("/meal-submissions/{submission_id}/submit")
async def submit_for_review(
    submission_id: str,
    payload: dict = Body(default={}),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Mark a draft submission as PENDING_REVIEW."""
    result = await db.execute(
        select(MealSubmission).where(
            MealSubmission.id == submission_id,
            MealSubmission.user_id == current_user.id,
        )
    )
    submission = result.scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if submission.status != "DRAFT":
        raise HTTPException(status_code=409, detail=f"Cannot submit — current status is {submission.status}.")

    photo_result = await db.execute(select(MealSubmissionPhoto).where(
        MealSubmissionPhoto.submission_id == submission.id
    ))
    if not photo_result.scalars().first():
        raise HTTPException(status_code=422, detail="Add a meal photo before submitting.")
    description = payload.get("description")
    if description is not None and not isinstance(description, str):
        raise HTTPException(status_code=422, detail="Description must be text.")
    if description and len(description) > 2000:
        raise HTTPException(status_code=422, detail="Description must be 2000 characters or fewer.")
    submission.description = description.strip() or None if description else None

    submission.status = "PENDING_REVIEW"
    submission.submitted_at = datetime.now(timezone.utc)

    # Update scheduled meal status
    meal_result = await db.execute(
        select(ScheduledMeal).where(ScheduledMeal.id == submission.scheduled_meal_id)
    )
    meal = meal_result.scalar_one_or_none()
    if meal:
        meal.status = "PENDING_REVIEW"

    await db.commit()
    return {"message": "Submitted for review.", "status": "PENDING_REVIEW"}
