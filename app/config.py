import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Values already in the environment win over .env.
load_dotenv()


def _bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    webhook_secret: str
    events_read_key: str
    github_webhook_secret: str
    mock_mode: bool
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout_seconds: float
    alert_webhook_url: str
    database_path: str


def get_settings() -> Settings:
    # Read on every call so tests (and restarts) pick up env changes.
    return Settings(
        webhook_secret=os.getenv("WEBHOOK_SECRET", ""),
        events_read_key=os.getenv("EVENTS_READ_KEY", ""),
        github_webhook_secret=os.getenv("GITHUB_WEBHOOK_SECRET", ""),
        mock_mode=_bool(os.getenv("MOCK_MODE", "true")),
        llm_base_url=os.getenv("LLM_BASE_URL", "").rstrip("/"),
        llm_api_key=os.getenv("LLM_API_KEY", ""),
        llm_model=os.getenv("LLM_MODEL", ""),
        llm_timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", "5")),
        alert_webhook_url=os.getenv("ALERT_WEBHOOK_URL", ""),
        database_path=os.getenv("DATABASE_PATH", "data/triage.db"),
    )
