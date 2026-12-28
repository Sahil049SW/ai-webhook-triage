import logging

import httpx
import pytest

from app.config import Settings
from app.notifier import format_alert, notify, sanitize_error
from app.schemas import Triage, WebhookEvent
from tests.helpers import VALID_TRIAGE_JSON, make_event

EVENT = WebhookEvent(**make_event())
TRIAGE = Triage.model_validate_json(VALID_TRIAGE_JSON)


def live_settings(**overrides):
    values = dict(
        webhook_secret="s", events_read_key="", github_webhook_secret="", mock_mode=False,
        llm_base_url="https://llm.example/v1", llm_api_key="sk-test", llm_model="test-model",
        llm_timeout_seconds=5,
        alert_webhook_url="https://hooks.slack.com/services/T000/B000/SECRET",
        database_path=":memory:",
    )
    values.update(overrides)
    return Settings(**values)


def test_http_error_log_redacts_webhook_url(monkeypatch, caplog):
    request = httpx.Request("POST", "https://hooks.slack.com/services/T000/B000/SECRET")
    response = httpx.Response(500, request=request)

    def fail(*args, **kwargs):
        response.raise_for_status()

    monkeypatch.setattr(httpx, "post", fail)

    with caplog.at_level("WARNING", logger="app.notifier"):
        assert notify(EVENT, TRIAGE, live_settings()) == "failed"

    assert "SECRET" not in caplog.text
    assert "https://hooks.slack.com" in caplog.text
    assert "HTTP 500" in caplog.text


def test_notify_never_raises_on_unexpected_error_and_hides_secret(monkeypatch, caplog):
    def boom(*args, **kwargs):
        raise RuntimeError("POST failed for https://hooks.slack.com/services/T000/B000/SECRET")

    monkeypatch.setattr(httpx, "post", boom)

    with caplog.at_level("WARNING", logger="app.notifier"):
        assert notify(EVENT, TRIAGE, live_settings()) == "failed"

    assert "SECRET" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_successful_alert_does_not_log_webhook_url(monkeypatch, caplog):
    real_client = httpx.Client

    def post(url, json=None, **kwargs):
        transport = httpx.MockTransport(lambda request: httpx.Response(200))
        with real_client(transport=transport, **kwargs) as client:
            return client.post(url, json=json)

    monkeypatch.setattr(httpx, "post", post)
    with caplog.at_level(logging.INFO):
        assert notify(EVENT, TRIAGE, live_settings()) == "sent"

    assert "SECRET" not in caplog.text
    assert "https://hooks.slack.com" not in caplog.text


def test_notify_returns_failed_on_malformed_url():
    assert notify(EVENT, TRIAGE, live_settings(alert_webhook_url="http://[bad")) == "failed"


def test_sanitize_error_strips_urls_and_credentials():
    cleaned = sanitize_error(
        "RuntimeError: failed https://user:pass@hooks.slack.com/services/T000/SECRET token=abc123"
    )
    assert "https://" not in cleaned
    assert "SECRET" not in cleaned
    assert "abc123" not in cleaned


@pytest.mark.parametrize("mention", [
    "<!channel>", "<!here>", "<!everyone>", "<@U12345>", "@everyone", "@here",
])
def test_slack_and_discord_mentions_are_neutralized(mention):
    triage = Triage(category="incident", priority="high",
                    summary=f"Alert {mention} now", suggested_action=f"Ping {mention}")
    alert = format_alert(EVENT, triage)
    assert mention.lower() not in alert.lower()
    assert "[mention]" in alert
