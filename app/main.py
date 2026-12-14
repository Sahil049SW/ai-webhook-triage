import hmac
import json
import logging
import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from app import db
from app.classifier import classify
from app.config import Settings, get_settings
from app.notifier import notify
from app.schemas import EventPage, EventRecord, Triage, WebhookEvent, WebhookResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.webhook_secret:
        raise RuntimeError("WEBHOOK_SECRET is not set; refusing to start")
    if not settings.mock_mode and not (settings.llm_base_url and settings.llm_model):
        raise RuntimeError("MOCK_MODE=false needs LLM_BASE_URL and LLM_MODEL; refusing to start")
    db.init_db(settings.database_path)
    log.info("Started (mock_mode=%s, db=%s)", settings.mock_mode, settings.database_path)
    yield


app = FastAPI(title="ai-webhook-triage", lifespan=lifespan)


def _key_matches(provided: str | None, expected: str) -> bool:
    # Both must be non-empty: an unset key must never match an empty header.
    return bool(provided) and bool(expected) and hmac.compare_digest(provided.encode(), expected.encode())


def verify_secret(
    x_webhook_secret: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not _key_matches(x_webhook_secret, settings.webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Webhook-Secret")


def verify_reader(
    x_webhook_secret: str | None = Header(default=None),
    x_read_key: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not (_key_matches(x_webhook_secret, settings.webhook_secret)
            or _key_matches(x_read_key, settings.events_read_key)):
        raise HTTPException(status_code=401, detail="Send X-Webhook-Secret or X-Read-Key")


def _row_triage(row: sqlite3.Row) -> Triage | None:
    if row["status"] != "processed":
        return None
    return Triage(category=row["category"], priority=row["priority"],
                  summary=row["summary"], suggested_action=row["suggested_action"])


@app.get("/health")
def health(settings: Settings = Depends(get_settings)):
    try:
        db.ping(settings.database_path)
    except sqlite3.Error as exc:
        log.error("Health check failed: %s", exc)
        return JSONResponse(status_code=503, content={"status": "error", "detail": "database unavailable"})
    return {"status": "ok"}


@app.get("/events", response_model=EventPage, dependencies=[Depends(verify_reader)])
def list_events(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    settings: Settings = Depends(get_settings),
) -> EventPage:
    rows, total = db.list_events(settings.database_path, limit, offset)
    items = [
        EventRecord(
            id=r["id"], idempotency_key=r["idempotency_key"], source=r["source"],
            event_type=r["event_type"], status=r["status"], classifier=r["classifier"],
            alert_status=r["alert_status"], triage=_row_triage(r), error=r["error"],
            received_at=r["received_at"], processed_at=r["processed_at"],
            payload=json.loads(r["raw_payload"]).get("payload", {}),
        )
        for r in rows
    ]
    return EventPage(items=items, total=total, limit=limit, offset=offset)


@app.post("/webhook", response_model=WebhookResponse, dependencies=[Depends(verify_secret)])
def receive_webhook(event: WebhookEvent, settings: Settings = Depends(get_settings)) -> WebhookResponse:
    path = settings.database_path
    event_id, is_new = db.insert_if_new(path, event)

    # A failed earlier attempt is reprocessed; processed or in-flight events are not.
    if not is_new and not db.reclaim_failed(path, event_id):
        row = db.get_event(path, event_id)
        log.info("Duplicate idempotency_key=%s (event %s); not reprocessed", event.idempotency_key, event_id)
        return WebhookResponse(event_id=event_id, duplicate=True, status=row["status"],
                               classifier=row["classifier"], alert_status=row["alert_status"],
                               triage=_row_triage(row))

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
