from typing import Any, Literal

from pydantic import BaseModel, Field

Category = Literal["security", "payment", "incident", "deployment", "customer_support", "other"]
Priority = Literal["critical", "high", "medium", "low"]
ClassifierUsed = Literal["mock", "llm", "fallback"]


class WebhookEvent(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=255)
    source: str = Field(default="unknown", max_length=100)
    event_type: str = Field(default="unknown", max_length=100)
    payload: dict[str, Any] = Field(default_factory=dict)


class Triage(BaseModel):
    category: Category
    priority: Priority
    summary: str = Field(min_length=1, max_length=500)
    suggested_action: str = Field(min_length=1, max_length=500)


class WebhookResponse(BaseModel):
    event_id: int
    duplicate: bool
    status: str
    classifier: ClassifierUsed | None = None
    alert_status: str | None = None
    triage: Triage | None = None
