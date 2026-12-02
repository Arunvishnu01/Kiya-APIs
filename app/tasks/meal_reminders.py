import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from celery import shared_task
from sqlalchemy import select, or_

from app.core.database import AsyncSessionLocal
from app.models.meal import MealPlanAssignment, MealSubmission, MealTemplateItem, ScheduledMeal
from app.models.notification import Notification
from app.models.user import NotificationPreference
from app.services.push_notifications import deliver_user_notification

logger = logging.getLogger(__name__)
LOCAL_TZ = ZoneInfo("Asia/Kolkata")
MEAL_REMINDER_TIMES = {
    "breakfast": (9, 0),
    "snack": (11, 0),
    "snacks": (11, 0),
    "lunch": (14, 0),
    "dinner": (21, 0),
}


async def _send_due_reminders() -> int:
    local_now = datetime.now(LOCAL_TZ)
    current_minute = local_now.hour * 60 + local_now.minute
    meal_types = [
        kind for kind, (hour, minute) in MEAL_REMINDER_TIMES.items()
        if 0 <= current_minute - (hour * 60 + minute) < 5
    ]
    if not meal_types:
        return 0

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ScheduledMeal, MealPlanAssignment, MealTemplateItem).join(
                MealPlanAssignment, ScheduledMeal.assignment_id == MealPlanAssignment.id
            ).join(
                MealTemplateItem, ScheduledMeal.meal_template_item_id == MealTemplateItem.id
            ).where(
                ScheduledMeal.scheduled_date == local_now.date(),
                ScheduledMeal.status == "NOT_SUBMITTED",
                MealPlanAssignment.status == "ACTIVE",
                MealPlanAssignment.start_date <= local_now.date(),
                or_(MealPlanAssignment.end_date.is_(None), MealPlanAssignment.end_date >= local_now.date()),
            )
        )
        rows = [row for row in result.all() if row[2].meal_type.strip().lower() in meal_types]
        sent_count = 0

        for scheduled, assignment, item in rows:
            item_type = item.meal_type.strip().lower()
            daily_types = ("snack", "snacks") if item_type in {"snack", "snacks"} else (item_type,)
            daily_entry = await db.execute(select(MealSubmission.id).where(
                MealSubmission.user_id == assignment.user_id,
                MealSubmission.scheduled_meal_id.is_(None),
                MealSubmission.meal_date == local_now.date(),
                MealSubmission.meal_type.in_(daily_types),
                MealSubmission.status.in_(("DRAFT", "PENDING_REVIEW", "COMPLETED", "CHANGES_REQUESTED")),
            ).limit(1))
            if daily_entry.scalar_one_or_none():
                continue

            dedupe_key = f"meal-reminder:{assignment.user_id}:{scheduled.id}:{local_now.date().isoformat()}"
            exists = await db.execute(select(Notification.id).where(Notification.dedupe_key == dedupe_key))
            if exists.scalar_one_or_none():
                continue

            preference_result = await db.execute(select(NotificationPreference).where(
                NotificationPreference.user_id == assignment.user_id
            ))
            preference = preference_result.scalar_one_or_none()
            if preference and (not preference.push_enabled or not preference.meal_reminders_enabled):
                continue

            meal_name = item_type
            title = f"Time to log your {meal_name}"
            body = f"You haven't added {item.title} yet. Add a photo and note when you're ready."
            notification = Notification(
                recipient_user_id=assignment.user_id,
                type="MEAL_REMINDER",
                title=title,
                body=body,
                dedupe_key=dedupe_key,
                delivery_status="PENDING",
            )
            db.add(notification)
            await db.flush()
            delivery_status = await deliver_user_notification(db, notification)
            if delivery_status == "SENT":
                sent_count += 1

        await db.commit()
        return sent_count


@shared_task(name="app.tasks.meal_reminders.send_due_meal_reminders")
def send_due_meal_reminders() -> int:
    """Send due reminders to users whose scheduled meal is still unsubmitted."""
    return asyncio.run(_send_due_reminders())
