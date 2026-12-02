from datetime import datetime, timezone
import uuid
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.api.dependencies import get_admin_user, require_role
from app.models.user import User, UserProfile, UserGoal
from app.models.meal import MealSubmission, ScheduledMeal, MealReview, MealRating, MealTemplateItem
from app.models.notification import Notification
from app.schemas.meal import MealReviewRequest
from app.schemas.notification import AdminBroadcastNotificationRequest
from app.services.push_notifications import (
    broadcast_admin_notification,
    deliver_user_notification,
)

router = APIRouter()


@router.post("/notifications/broadcast")
async def send_admin_broadcast(
    payload: AdminBroadcastNotificationRequest,
    current_admin: User = Depends(require_role("ADMIN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Save an announcement for every active user and send it through FCM."""
    return await broadcast_admin_notification(db, payload.title, payload.body)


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
    db.add(MealRating(
        submission_id=submission.id,
        user_id=submission.user_id,
        reviewer_user_id=current_admin.id,
        score=payload.score,
    ))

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

    approved = payload.decision == "APPROVED"
    notification = Notification(
        recipient_user_id=submission.user_id,
        type="MEAL_REVIEW",
        title="Meal review complete",
        body=(
            f"Your meal was approved and rated {payload.score}/100."
            if approved
            else f"Your meal was rated {payload.score}/100. Please check the admin feedback."
        ),
        dedupe_key=f"meal-review:{submission.id}",
        delivery_status="PENDING",
    )
    db.add(notification)
    await db.commit()
    delivery_status = await deliver_user_notification(db, notification)
    return {
        "message": f"Submission {payload.decision.lower()}.",
        "new_status": submission.status,
        "notification_delivery": delivery_status,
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
        search_term = f"%{search.strip()}%"
        query = query.where(or_(
            UserProfile.full_name.ilike(search_term),
            UserModel.email.ilike(search_term),
            UserModel.phone_e164.ilike(search_term),
        ))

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


@router.get("/users/{user_id}")
async def get_user_detail(
    user_id: str,
    current_admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Admin view of a user's profile, goals, meal history, and approved-meal marks."""
    from datetime import date, timedelta
    from app.models.meal import MealSubmission

    try:
        parsed_user_id = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="User not found.")

    result = await db.execute(
        select(User, UserProfile).join(
            UserProfile, User.id == UserProfile.user_id
        ).where(
            User.id == parsed_user_id,
            User.role == "USER",
            User.deleted_at.is_(None),
        )
    )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    user, profile = row

    goals_result = await db.execute(
        select(UserGoal).where(UserGoal.user_id == user.id, UserGoal.ended_at.is_(None))
    )
    submissions_result = await db.execute(
        select(MealSubmission).options(
            selectinload(MealSubmission.photos),
            selectinload(MealSubmission.scheduled_meal).selectinload(ScheduledMeal.template_item),
        ).where(
            MealSubmission.user_id == user.id
        ).order_by(MealSubmission.meal_date.desc(), MealSubmission.created_at.desc())
    )
    submissions = submissions_result.scalars().all()
    ratings_result = await db.execute(
        select(MealRating, MealSubmission.meal_date, MealSubmission.created_at).join(
            MealSubmission, MealRating.submission_id == MealSubmission.id
        ).where(MealRating.user_id == user.id)
    )
    rating_rows = ratings_result.all()
    ratings_by_submission = {str(r.submission_id): r.score for r, _, _ in rating_rows}
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    week_start = today - timedelta(days=today.weekday())

    def average_score(rows):
        return round(sum(row[0].score for row in rows) / len(rows)) if rows else None

    today_ratings = [
        row for row in rating_rows
        if (row[1] or row[2].date()) == today
    ]
    weekly_ratings = [
        row for row in rating_rows
        if week_start <= (row[1] or row[2].date()) <= today
    ]
    marks = {
        "today_score": average_score(today_ratings),
        "this_week_score": average_score(weekly_ratings),
    }
    meals = [
        {
            "id": str(s.id),
            "date": (s.meal_date or s.created_at.date()).isoformat(),
            "meal_type": s.meal_type or (s.scheduled_meal.template_item.meal_type if s.scheduled_meal else "meal"),
            "title": s.meal_title or (s.scheduled_meal.template_item.title if s.scheduled_meal else "Meal"),
            "status": s.status,
            "score": ratings_by_submission.get(str(s.id)),
            "description": s.description,
            "photos": [f"/uploads/{photo.object_key}" for photo in s.photos],
        }
        for s in submissions
    ]
    return {
        "id": str(user.id), "name": profile.full_name, "email": user.email,
        "phone": user.phone_e164, "status": user.status,
        "created_at": user.created_at.isoformat(),
        "onboarding_completed": profile.onboarding_completed_at is not None,
        "date_of_birth": profile.date_of_birth.isoformat() if profile.date_of_birth else None,
        "height_cm": float(profile.height_cm) if profile.height_cm is not None else None,
        "activity_preference": profile.activity_preference,
        "goals": [
            {"type": goal.goal_type, "is_primary": goal.is_primary}
            for goal in goals_result.scalars().all()
        ],
        "marks": marks,
        "meals": meals,
    }
