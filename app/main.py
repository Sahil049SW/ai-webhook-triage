import hmac
import json
import logging
import sqlite3
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app import db, github
from app.config import Settings, get_settings
from app.schemas import EventPage, EventRecord, Triage, WebhookEvent, WebhookResponse
from app.worker import Worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("app")

SHUTDOWN_GRACE_SECONDS = 15  # let an in-flight LLM call finish; docker-compose allows 20s
MAX_BODY_BYTES = 1024 * 1024
INSECURE_SECRETS = {"change-me", "changeme", "secret", "replace-me"}


class BodySizeLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        content_length = dict(scope.get("headers", [])).get(b"content-length")
        if content_length is not None:
            try:
                if int(content_length) > MAX_BODY_BYTES:
                    await self._too_large(scope, receive, send)
                    return
            except ValueError:
                pass
        chunks = []
        received = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            received += len(body)
            if received > MAX_BODY_BYTES:
                await self._too_large(scope, receive, send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)

    async def _too_large(self, scope, receive, send):
        await JSONResponse(status_code=413, content={"detail": "Request body too large"})(scope, receive, send)


def _validate_url(name: str, value: str) -> None:
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a valid http(s) URL") from exc
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or any(ch.isspace() for ch in parsed.hostname)):
        raise RuntimeError(f"{name} must be an http(s) URL with a hostname and no embedded credentials")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.webhook_secret:
        raise RuntimeError("WEBHOOK_SECRET is not set; refusing to start")
    if settings.webhook_secret.strip().lower() in INSECURE_SECRETS:
        raise RuntimeError("WEBHOOK_SECRET is a known placeholder; refusing to start")
    for name, url in (("LLM_BASE_URL", settings.llm_base_url), ("ALERT_WEBHOOK_URL", settings.alert_webhook_url)):
        if url:
            _validate_url(name, url)
    if not settings.mock_mode and not (settings.llm_base_url and settings.llm_model):
        raise RuntimeError("MOCK_MODE=false needs LLM_BASE_URL and LLM_MODEL; refusing to start")
    db.init_db(settings.database_path)
    app.state.worker = Worker()
    app.state.worker.start()
    log.info("Started (mock_mode=%s, db=%s)", settings.mock_mode, settings.database_path)
    yield
    app.state.worker.stop(SHUTDOWN_GRACE_SECONDS)


app = FastAPI(title="ai-webhook-triage", lifespan=lifespan)
app.add_middleware(BodySizeLimitMiddleware)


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


def _record(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        id=row["id"], idempotency_key=row["idempotency_key"], source=row["source"],
        event_type=row["event_type"], status=row["status"], attempts=row["attempts"],
        classifier=row["classifier"], alert_status=row["alert_status"], triage=_row_triage(row),
        error=row["error"], received_at=row["received_at"], processed_at=row["processed_at"],
        payload=json.loads(row["raw_payload"]).get("payload", {}),
    )


@app.get("/health")
def health(request: Request, settings: Settings = Depends(get_settings)):
    try:
        db.ping(settings.database_path)
    except sqlite3.Error as exc:
        log.error("Health check failed: %s", exc)
        return JSONResponse(status_code=503, content={"status": "error", "detail": "database unavailable"})
    if not request.app.state.worker.is_alive():
        return JSONResponse(status_code=503, content={"status": "error", "detail": "worker stopped"})
    return {"status": "ok"}


@app.get("/events", response_model=EventPage, dependencies=[Depends(verify_reader)])
def list_events(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    settings: Settings = Depends(get_settings),
) -> EventPage:
    rows, total = db.list_events(settings.database_path, limit, offset)
    return EventPage(items=[_record(r) for r in rows], total=total, limit=limit, offset=offset)


@app.get("/events/{event_id}", response_model=EventRecord, dependencies=[Depends(verify_reader)])
def get_event(event_id: int, settings: Settings = Depends(get_settings)) -> EventRecord:
    row = db.get_event(settings.database_path, event_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return _record(row)


def _enqueue(event: WebhookEvent, request: Request, response: Response, settings: Settings,
             body_digest: str | None = None) -> WebhookResponse:
    """Store the event and wake the worker. Shared by every webhook endpoint."""
    path = settings.database_path
    event_id, is_new = db.insert_if_new(path, event, body_digest)

    # New events, and resends of failed ones, are queued for the worker.
    if is_new or db.reclaim_failed(path, event_id):
        request.app.state.worker.wake()
        log.info("Event %s queued (source=%s, idempotency_key=%s)", event_id, event.source, event.idempotency_key)
        return WebhookResponse(event_id=event_id, duplicate=False, status="received",
                               status_url=f"/events/{event_id}")

    row = db.get_event(path, event_id)
    log.info("Duplicate idempotency_key=%s (event %s); not reprocessed", event.idempotency_key, event_id)
    response.status_code = 200
    return WebhookResponse(event_id=event_id, duplicate=True, status=row["status"],
                           status_url=f"/events/{event_id}", classifier=row["classifier"],
                           alert_status=row["alert_status"], triage=_row_triage(row))


@app.post(
    "/webhook",
    status_code=202,
    response_model=WebhookResponse,
    dependencies=[Depends(verify_secret)],
    responses={200: {"description": "Duplicate idempotency_key: current state, not reprocessed"}},
)
def receive_webhook(
    event: WebhookEvent,
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
) -> WebhookResponse:
    return _enqueue(event, request, response, settings)


@app.post(
    "/webhook/github",
    status_code=202,
    response_model=WebhookResponse,
    responses={200: {"description": "Duplicate delivery, or a ping: nothing queued"}},
)
async def receive_github(
    request: Request,
    response: Response,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
):
    if not settings.github_webhook_secret:
        raise HTTPException(status_code=404, detail="GitHub endpoint disabled: GITHUB_WEBHOOK_SECRET is not set")

    raw = await request.body()  # the signature covers these exact bytes, so verify before parsing
    if not github.signature_valid(settings.github_webhook_secret, raw, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Hub-Signature-256")

    if x_github_event == "ping":  # sent when the webhook is created; not worth an audit-trail row
        return JSONResponse(status_code=200, content={"status": "pong"})
    if not x_github_delivery or not x_github_event:
        raise HTTPException(status_code=400, detail="Missing X-GitHub-Delivery or X-GitHub-Event header")
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise HTTPException(status_code=415, detail="Set the GitHub webhook's content type to application/json")

    try:
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError("body is not a JSON object")
        event = github.to_event(x_github_delivery, x_github_event, body)
    except (ValueError, ValidationError, RecursionError) as exc:  # JSONDecodeError is a ValueError
        raise HTTPException(status_code=400, detail=f"Invalid GitHub payload: {type(exc).__name__}") from exc

    # SQLite calls block, so keep them off the event loop.
    return await run_in_threadpool(_enqueue, event, request, response, settings, github.body_digest(raw))
