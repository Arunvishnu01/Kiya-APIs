import uuid
from datetime import date, datetime
from typing import List, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class MealPhotoResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    object_key: str
    content_type: str
    size_bytes: int
    uploaded_at: datetime


class MealReviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    decision: str
    comment: Optional[str] = None
    reviewed_at: datetime
    reviewer_user_id: Optional[uuid.UUID] = None


class MealSubmissionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    scheduled_meal_id: uuid.UUID
    status: str
    revision_no: int
    description: Optional[str] = None
    submitted_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    photos_count: int = 0
    photos: List[MealPhotoResponse] = []
    review: Optional[MealReviewResponse] = None


class ScheduledMealResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    meal_type: str
    title: str
    instructions: Optional[str] = None
    scheduled_date: date
    status: str
    submission: Optional[MealSubmissionResponse] = None


class MealSubmitRequest(BaseModel):
    pass


class DailyMealSubmissionCreate(BaseModel):
    # Keep the previous values accepted during app upgrades; current clients
    # submit the numbered daily slots.
    meal_type: str
    title: str = Field(min_length=1, max_length=150)
    description: Optional[str] = Field(default=None, max_length=2000)
    meal_date: date = Field(default_factory=date.today)

    @field_validator("meal_type", mode="before")
    @classmethod
    def normalize_meal_type(cls, value):
        if not isinstance(value, str):
            raise ValueError("Choose Meal 1, Meal 2, Meal 3, or Meal 4.")
        normalized = value.strip().lower().replace(" ", "_").replace("-", "_")
        if normalized in {"1", "2", "3", "4"}:
            normalized = f"meal_{normalized}"
        allowed = {
            "meal_1", "meal_2", "meal_3", "meal_4",
            "breakfast", "lunch", "dinner", "snacks",
        }
        if normalized not in allowed:
            raise ValueError("Choose Meal 1, Meal 2, Meal 3, or Meal 4.")
        return normalized

    @field_validator("title", mode="before")
    @classmethod
    def trim_and_require_title(cls, value):
        if not isinstance(value, str):
            raise ValueError("Meal name is required.")
        value = value.strip()
        if not value:
            raise ValueError("Meal name is required.")
        return value

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Description must be text.")
        return value.strip() or None


class MealReviewRequest(BaseModel):
    decision: str = Field(pattern="^(APPROVED|CHANGES_REQUESTED)$")
    comment: Optional[str] = None
    score: int = Field(ge=0, le=100)


class MealPhotoCreate(BaseModel):
    object_key: str
    content_type: str
    size_bytes: int


class MealSubmissionCreateRequest(BaseModel):
    photos: List[MealPhotoCreate] = []
