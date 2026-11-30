from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.api.dependencies import get_admin_user
from app.models.user import User, UserProfile
from app.models.meal import MealSubmission, ScheduledMeal, MealReview, MealTemplateItem
from app.schemas.meal import MealReviewRequest

router = APIRouter()


@router.get("/dashboard")
async def admin_dashboard(
    current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Admin dashboard: pending reviews, action counts."""
    # Count pending reviews
    pending_result = await db.execute(
        select(func.count(MealSubmission.id)).where(
            MealSubmission.status == "PENDING_REVIEW"
        )
    )
    pending_count = int(pending_result.scalar() or 0)

    # Recent pending submissions
    recent_result = await db.execute(
        select(MealSubmission, UserProfile).options(
            selectinload(MealSubmission.scheduled_meal).selectinload(ScheduledMeal.template_item),
            selectinload(MealSubmission.photos),
        ).join(
            UserProfile, MealSubmission.user_id == UserProfile.user_id
        ).where(
            MealSubmission.status == "PENDING_REVIEW"
        ).order_by(MealSubmission.submitted_at.desc()).limit(10)
    )
    recent = recent_result.all()

    return {
        "pending_reviews": pending_count,
        "recent_submissions": [
            {
                "id": str(s.id),
                "user_name": p.full_name,
                "submitted_at": s.submitted_at,
                "description": s.description,
                "meal_type": s.meal_type or (s.scheduled_meal.template_item.meal_type if s.scheduled_meal else "meal"),
                "meal_title": s.meal_title or (s.scheduled_meal.template_item.title if s.scheduled_meal else "Meal"),
                "photos": [
                    {"url": f"/uploads/{photo.object_key}", "content_type": photo.content_type}
                    for photo in s.photos
                ],
                "status": s.status,
            }
            for s, p in recent
        ],
    }


@router.get("/meal-submissions")
async def list_meal_submissions(
    submission_status: str = Query("PENDING_REVIEW", alias="status"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, le=50),
    current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Admin review queue — paginated submissions by status."""
    offset = (page - 1) * limit
    result = await db.execute(
        select(MealSubmission, UserProfile).options(
            selectinload(MealSubmission.scheduled_meal).selectinload(ScheduledMeal.template_item),
            selectinload(MealSubmission.photos),
            selectinload(MealSubmission.review),
        ).join(
            UserProfile, MealSubmission.user_id == UserProfile.user_id
        ).where(
            MealSubmission.status == submission_status
        ).order_by(MealSubmission.submitted_at.desc()).limit(limit).offset(offset)
    )
    rows = result.all()
    return {
        "submissions": [
            {
                "id": str(s.id),
                "user_name": p.full_name,
                "user_id": str(s.user_id),
                "status": s.status,
                "revision_no": s.revision_no,
                "submitted_at": s.submitted_at,
                "meal_type": s.meal_type or (s.scheduled_meal.template_item.meal_type if s.scheduled_meal else "meal"),
                "meal_title": s.meal_title or (s.scheduled_meal.template_item.title if s.scheduled_meal else "Meal"),
                "meal_date": (s.meal_date or (s.scheduled_meal.scheduled_date if s.scheduled_meal else None)),
                "description": s.description,
                "photos": [
                    {"url": f"/uploads/{photo.object_key}", "content_type": photo.content_type}
                    for photo in s.photos
                ],
            }
            for s, p in rows
        ],
        "page": page,
        "limit": limit,
    }


@router.get("/meal-submissions/{submission_id}")
async def get_meal_submission(
    submission_id: str,
    current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(MealSubmission, UserProfile).options(
        selectinload(MealSubmission.scheduled_meal).selectinload(ScheduledMeal.template_item),
        selectinload(MealSubmission.photos),
        selectinload(MealSubmission.review),
    ).join(
        UserProfile, MealSubmission.user_id == UserProfile.user_id
    ).where(MealSubmission.id == submission_id))
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Submission not found.")
    submission, profile = row
    scheduled = submission.scheduled_meal
    item = scheduled.template_item if scheduled else None
    return {
        "id": str(submission.id), "user_name": profile.full_name,
        "user_id": str(submission.user_id), "status": submission.status,
        "meal_type": submission.meal_type or (item.meal_type if item else "meal"),
        "meal_title": submission.meal_title or (item.title if item else "Meal"),
        "meal_date": (submission.meal_date or (scheduled.scheduled_date if scheduled else None)),
        "description": submission.description,
        "photos": [
            {"url": f"/uploads/{photo.object_key}", "content_type": photo.content_type}
            for photo in submission.photos
        ],
        "review": {
            "decision": submission.review.decision,
            "comment": submission.review.comment,
        } if submission.review else None,
    }


@router.post("/meal-submissions/{submission_id}/review")
async def review_meal_submission(
    submission_id: str,
    payload: MealReviewRequest,
    current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Approve or request changes on a meal submission."""
    result = await db.execute(
        select(MealSubmission).where(MealSubmission.id == submission_id)
    )
    submission = result.scalar_one_or_none()
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if submission.status != "PENDING_REVIEW":
        raise HTTPException(status_code=409, detail=f"Cannot review — status is {submission.status}.")

    # Check no existing review (prevent double review)
    existing_review = await db.execute(
        select(MealReview).where(MealReview.submission_id == submission_id)
    )
    if existing_review.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="This submission has already been reviewed.")

    # Create review record
    review = MealReview(
        submission_id=submission_id,
        reviewer_user_id=current_admin.id,
        decision=payload.decision,
        comment=payload.comment,
        reviewed_at=datetime.now(timezone.utc),
    )
    db.add(review)

    # Update submission status
    if payload.decision == "APPROVED":
        submission.status = "COMPLETED"
        submission.completed_at = datetime.now(timezone.utc)
        # Update scheduled meal
        meal_result = await db.execute(
            select(ScheduledMeal).where(ScheduledMeal.id == submission.scheduled_meal_id)
        ) if submission.scheduled_meal_id else None
        meal = meal_result.scalar_one_or_none() if meal_result else None
        if meal:
            meal.status = "COMPLETED"
    else:
        submission.status = "CHANGES_REQUESTED"
        meal_result = await db.execute(
            select(ScheduledMeal).where(ScheduledMeal.id == submission.scheduled_meal_id)
        ) if submission.scheduled_meal_id else None
        meal = meal_result.scalar_one_or_none() if meal_result else None
        if meal:
            meal.status = "CHANGES_REQUESTED"

    await db.commit()
    return {
        "message": f"Submission {payload.decision.lower()}.",
        "new_status": submission.status,
    }


@router.get("/users")
async def list_users(
    search: str = Query(""),
    page: int = Query(1, ge=1),
    limit: int = Query(20, le=50),
    current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Search and list users (non-admin users)."""
    from app.models.user import User as UserModel
    offset = (page - 1) * limit
    query = select(UserModel, UserProfile).join(
        UserProfile, UserModel.id == UserProfile.user_id
    ).where(
        UserModel.role == "USER",
        UserModel.deleted_at.is_(None),
    )
    if search:
        query = query.where(UserProfile.full_name.ilike(f"%{search}%"))

    result = await db.execute(query.limit(limit).offset(offset))
    rows = result.all()
    return {
        "users": [
            {
                "id": str(u.id),
                "name": p.full_name,
                "email": u.email,
                "phone": u.phone_e164,
                "status": u.status,
                "onboarding_completed": p.onboarding_completed_at is not None,
            }
            for u, p in rows
        ]
    }
