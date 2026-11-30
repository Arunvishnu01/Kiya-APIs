from celery import Celery
from celery.schedules import crontab
from app.core.config import settings

celery_app = Celery(
    "kiya_tasks",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=["app.tasks.meal_reminders"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Kolkata",
    enable_utc=True,
    beat_schedule={
        "check-unsubmitted-meals-every-minute": {
            "task": "app.tasks.meal_reminders.send_due_meal_reminders",
            "schedule": crontab(minute="*"),
        },
    },
)
