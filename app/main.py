import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException

from app import db
from app.classifier import classify
from app.config import Settings, get_settings
from app.notifier import notify
from app.schemas import Triage, WebhookEvent, WebhookResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.webhook_secret:
        raise RuntimeError("WEBHOOK_SECRET is not set; refusing to start")
    db.init_db(settings.database_path)
    log.info("Started (mock_mode=%s, db=%s)", settings.mock_mode, settings.database_path)
    yield


app = FastAPI(title="ai-webhook-triage", lifespan=lifespan)


def verify_secret(
    x_webhook_secret: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not x_webhook_secret or not hmac.compare_digest(
        x_webhook_secret.encode(), settings.webhook_secret.encode()
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Webhook-Secret")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/webhook", response_model=WebhookResponse, dependencies=[Depends(verify_secret)])
def receive_webhook(event: WebhookEvent, settings: Settings = Depends(get_settings)) -> WebhookResponse:
    path = settings.database_path
    event_id, is_new = db.insert_if_new(path, event)

    # A failed earlier attempt is reprocessed; processed or in-flight events are not.
    if not is_new and not db.reclaim_failed(path, event_id):
        row = db.get_event(path, event_id)
        triage = None
        if row["status"] == "processed":
            triage = Triage(category=row["category"], priority=row["priority"],
                            summary=row["summary"], suggested_action=row["suggested_action"])
        log.info("Duplicate idempotency_key=%s (event %s); not reprocessed", event.idempotency_key, event_id)
        return WebhookResponse(event_id=event_id, duplicate=True, status=row["status"],
                               classifier=row["classifier"], alert_status=row["alert_status"], triage=triage)

    try:
        triage, used = classify(event, settings)
        alert_status = notify(event, triage, settings)
        db.mark_processed(path, event_id, triage, used, alert_status)
    except Exception as exc:
        log.exception("Processing failed for event %s", event_id)
        db.mark_failed(path, event_id, f"{type(exc).__name__}: {exc}")
        raise HTTPException(status_code=500, detail="Processing failed") from exc

    log.info("Event %s processed: %s/%s via %s, alert %s",
             event_id, triage.category, triage.priority, used, alert_status)
    return WebhookResponse(event_id=event_id, duplicate=False, status="processed",
                           classifier=used, alert_status=alert_status, triage=triage)
