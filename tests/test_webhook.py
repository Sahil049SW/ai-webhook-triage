import json

import httpx
import pytest
from fastapi.testclient import TestClient

import app.classifier
import app.main
from app.main import app as fastapi_app
from tests.helpers import HEADERS, VALID_TRIAGE_JSON, make_event, rows


def test_valid_event_is_triaged_and_logged(client, db_path):
    resp = client.post("/webhook", json=make_event(), headers=HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["duplicate"] is False
    assert body["status"] == "processed"
    assert body["classifier"] == "mock"
    assert body["alert_status"] == "logged"
    assert body["triage"]["category"] == "payment"
    assert body["triage"]["priority"] == "high"  # "failed"/"declined" escalate payments
    assert "Card declined" in body["triage"]["summary"]
    assert body["triage"]["suggested_action"]

    [row] = rows(db_path)
    assert row["status"] == "processed"
    assert row["category"] == "payment"
    assert '"cus_123"' in row["raw_payload"]


def test_duplicate_idempotency_key_returns_200_without_reprocessing(client, db_path, monkeypatch):
    calls = []
    real_classify = app.main.classify
    monkeypatch.setattr(app.main, "classify", lambda *a: calls.append(1) or real_classify(*a))

    first = client.post("/webhook", json=make_event("dup-1"), headers=HEADERS)
    second = client.post("/webhook", json=make_event("dup-1"), headers=HEADERS)

    assert first.status_code == second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert second.json()["triage"] == first.json()["triage"]
    assert len(calls) == 1
    assert len(rows(db_path)) == 1


@pytest.mark.parametrize("headers", [{"X-Webhook-Secret": "wrong"}, {}], ids=["wrong", "missing"])
def test_invalid_secret_is_rejected(client, db_path, headers):
    resp = client.post("/webhook", json=make_event(), headers=headers)

    assert resp.status_code == 401
    assert rows(db_path) == []


def test_missing_idempotency_key_is_rejected(client):
    event = make_event()
    del event["idempotency_key"]
    assert client.post("/webhook", json=event, headers=HEADERS).status_code == 422


def _raise_timeout(*args, **kwargs):
    raise httpx.ReadTimeout("timed out")


@pytest.mark.parametrize(
    "fake_post_chat",
    [
        _raise_timeout,
        lambda *a, **k: '{"category": "nonsense", "priority": "high", "summary": "x", "suggested_action": "y"}',
        lambda *a, **k: "not json at all",
    ],
    ids=["timeout", "invalid-category", "not-json"],
)
def test_llm_failure_falls_back_to_rules(client, monkeypatch, fake_post_chat):
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setattr(app.classifier, "_post_chat", fake_post_chat)

    resp = client.post("/webhook", json=make_event(), headers=HEADERS)

    assert resp.status_code == 200
    body = resp.json()
    assert body["classifier"] == "fallback"
    assert body["triage"]["category"] == "payment"  # same result as the rule-based classifier
    assert body["alert_status"] == "skipped"  # live mode, no ALERT_WEBHOOK_URL


def test_llm_response_is_used_when_valid(client, monkeypatch):
    monkeypatch.setenv("MOCK_MODE", "false")
    llm_reply = ('```json\n{"category": "incident", "priority": "critical", '
                 '"summary": "Billing service is down", "suggested_action": "Page on-call"}\n```')
    monkeypatch.setattr(app.classifier, "_post_chat", lambda *a, **k: llm_reply)

    body = client.post("/webhook", json=make_event(), headers=HEADERS).json()

    assert body["classifier"] == "llm"
    assert body["triage"] == {"category": "incident", "priority": "critical",
                              "summary": "Billing service is down", "suggested_action": "Page on-call"}


def test_failed_event_is_reprocessed_on_retry(client, db_path, monkeypatch):
    real_classify = app.main.classify
    attempts = []

    def flaky_classify(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("disk full")
        return real_classify(*args)

    monkeypatch.setattr(app.main, "classify", flaky_classify)
    failing_client = TestClient(fastapi_app, raise_server_exceptions=False)

    first = failing_client.post("/webhook", json=make_event("retry-1"), headers=HEADERS)
    second = client.post("/webhook", json=make_event("retry-1"), headers=HEADERS)

    assert first.status_code == 500
    assert second.status_code == 200
    assert second.json()["duplicate"] is False
    assert second.json()["status"] == "processed"
    [row] = rows(db_path)
    assert row["status"] == "processed" and row["error"] is None


def test_llm_http_request_shape(client, monkeypatch, fake_llm):
    """Goes through the real _post_chat/httpx code; only the network is faked."""
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1/")  # trailing slash is stripped
    seen = fake_llm(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": VALID_TRIAGE_JSON}}]}))

    body = client.post("/webhook", json=make_event(), headers=HEADERS).json()

    assert body["classifier"] == "llm"
    assert body["triage"]["suggested_action"] == "Email the customer"
    [request] = seen
    sent = json.loads(request.content)
    assert str(request.url) == "https://llm.example/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    assert sent["model"] == "test-model"
    assert sent["response_format"] == {"type": "json_object"}
