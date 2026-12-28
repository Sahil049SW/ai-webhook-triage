import logging
import re
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.schemas import Triage, WebhookEvent

log = logging.getLogger(__name__)

MENTION_RE = re.compile(r"<!(?:channel|here|everyone)>|<@[^>]*>|@(?:everyone|here)\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_CRED_RE = re.compile(r"\b(bearer|token|api[_-]?key|secret|password)\b(\s*[:=]\s*|\s+)\S+", re.IGNORECASE)


def describe_exception(exc: Exception) -> str:
    parts = [type(exc).__name__]
    try:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    except Exception:
        status = None
    if status is not None:
        parts.append(f"HTTP {status}")
    try:
        url = getattr(getattr(exc, "request", None), "url", None)
    except Exception:
        url = None
    if url is not None:
        try:
            parsed = urlsplit(str(url))
            if parsed.scheme and parsed.hostname:
                parts.append(f"{parsed.scheme}://{parsed.hostname}")
        except ValueError:
            pass
    return " ".join(parts)


def sanitize_error(text: str) -> str:
    text = _URL_RE.sub("<url>", text)
    text = _CRED_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", text)
    return text[:1000]


def _neutralize_mentions(text: str) -> str:
    return MENTION_RE.sub("[mention]", text)


def format_alert(event: WebhookEvent, triage: Triage) -> str:
    text = (
        f"[{triage.priority.upper()}] {triage.category} | {event.source}/{event.event_type}\n"
        f"{triage.summary}\n"
        f"Action: {triage.suggested_action}"
    )
    return _neutralize_mentions(text)


def notify(event: WebhookEvent, triage: Triage, settings: Settings) -> str:
    """Send the alert. Returns logged | skipped | sent | failed; never raises."""
    text = format_alert(event, triage)

    if settings.mock_mode:
        log.info("ALERT (mock mode, not sent):\n%s", text)
        return "logged"
    if not settings.alert_webhook_url:
        log.info("ALERT_WEBHOOK_URL not set; alert not sent")
        return "skipped"

    url = settings.alert_webhook_url
    is_discord = "discord.com/" in url or "discordapp.com/" in url
    body = {"content": text} if is_discord else {"text": text}  # Discord vs Slack incoming webhook
    try:
        httpx.post(url, json=body, timeout=5).raise_for_status()
        return "sent"
    except Exception as exc:
        log.warning("Alert delivery failed (%s)", describe_exception(exc))
        return "failed"
