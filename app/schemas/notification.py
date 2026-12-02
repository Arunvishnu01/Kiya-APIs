from pydantic import BaseModel, ConfigDict, Field


class AdminBroadcastNotificationRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=2000)
