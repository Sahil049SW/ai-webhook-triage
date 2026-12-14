import logging

import httpx

from app.config import Settings
from app.schemas import Triage, WebhookEvent

log = logging.getLogger(__name__)


def format_alert(event: WebhookEvent, triage: Triage) -> str:
    return (
        f"[{triage.priority.upper()}] {triage.category} | {event.source}/{event.event_type}\n"
        f"{triage.summary}\n"
        f"Action: {triage.suggested_action}"
    )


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
    except httpx.HTTPError as exc:
        log.warning("Alert delivery failed (%s: %s)", type(exc).__name__, exc)
        return "failed"
