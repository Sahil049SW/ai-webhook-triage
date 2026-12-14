import json

import httpx
import pytest

from app.classifier import _parse_triage, classify, rule_based_classify
from app.config import Settings
from app.schemas import WebhookEvent
from tests.helpers import VALID_TRIAGE_JSON, make_event

LIVE = Settings(
    webhook_secret="s", events_read_key="", github_webhook_secret="", mock_mode=False,
    llm_base_url="https://llm.example/v1", llm_api_key="sk-test", llm_model="test-model",
    llm_timeout_seconds=5, alert_webhook_url="", database_path=":memory:",
)
EVENT = WebhookEvent(**make_event())


def ok(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def uses_json_mode(request):
    return "response_format" in json.loads(request.content)


def test_retries_without_response_format_when_provider_rejects_it(fake_llm):
    def handler(request):
        if uses_json_mode(request):
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        return ok(f"Sure, here is the triage:\n```json\n{VALID_TRIAGE_JSON}\n```")

    seen = fake_llm(handler)
    triage, used = classify(EVENT, LIVE)

    assert used == "llm"
    assert triage.summary == "Card declined"
    assert [uses_json_mode(r) for r in seen] == [True, False]


def test_falls_back_to_rules_when_retry_is_also_rejected(fake_llm):
    seen = fake_llm(lambda request: httpx.Response(400, json={"error": "bad request"}))

    triage, used = classify(EVENT, LIVE)

    assert used == "fallback"
    assert triage.category == "payment"
    assert len(seen) == 2


@pytest.mark.parametrize("status", [401, 429, 500])
def test_other_http_errors_do_not_retry(fake_llm, status):
    seen = fake_llm(lambda request: httpx.Response(status))

    assert classify(EVENT, LIVE)[1] == "fallback"
    assert len(seen) == 1


def test_timeout_does_not_retry(fake_llm):
    def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    seen = fake_llm(handler)

    assert classify(EVENT, LIVE)[1] == "fallback"
    assert len(seen) == 1


@pytest.mark.parametrize("content", [
    VALID_TRIAGE_JSON,
    f"```json\n{VALID_TRIAGE_JSON}\n```",
    f"Here you go: {VALID_TRIAGE_JSON} Let me know if you need more.",
], ids=["bare", "fenced", "prose"])
def test_parse_triage_tolerates_wrapping(content):
    assert _parse_triage(content).suggested_action == "Email the customer"


def test_parse_triage_rejects_reply_without_json():
    with pytest.raises(ValueError):
        _parse_triage("I can't help with that.")


@pytest.mark.parametrize("payload, expected", [
    ({"title": "Top-level title", "error": {"message": "nested message"}}, "Top-level title"),
    ({"pull_request": {"title": "Nested title"}}, "Nested title"),
    ({"message": "Top-level message", "head_commit": {"message": "nested"}}, "Top-level message"),
    ({"head_commit": {"message": "Fix retry"}, "workflow_run": {"display_title": "Bump client"}}, "Fix retry"),
], ids=["top-level-beats-nested", "nested-title", "top-level-message", "first-nested-container"])
def test_summary_headline_prefers_top_level_text(payload, expected):
    event = WebhookEvent(**make_event(payload=payload))
    assert rule_based_classify(event).summary.endswith(f": {expected}")
