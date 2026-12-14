import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

import app.classifier
import app.main
from app.main import app as fastapi_app

SECRET = "test-secret"
HEADERS = {"X-Webhook-Secret": SECRET}


def make_event(key="evt-1", **overrides):
    event = {
        "idempotency_key": key,
        "source": "stripe",
        "event_type": "invoice.payment_failed",
        "payload": {"customer": "cus_123", "amount": 4900, "message": "Card declined for invoice INV-42"},
    }
    event.update(overrides)
    return event


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "test.db")


@pytest.fixture
def client(monkeypatch, db_path):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("MOCK_MODE", "true")
    monkeypatch.setenv("DATABASE_PATH", db_path)
    monkeypatch.setenv("ALERT_WEBHOOK_URL", "")
    with TestClient(fastapi_app) as c:  # context manager runs the lifespan (DB init)
        yield c


def rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM events").fetchall()
    finally:
        conn.close()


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
        lambda *a: '{"category": "nonsense", "priority": "high", "summary": "x", "suggested_action": "y"}',
        lambda *a: "not json at all",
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
    monkeypatch.setattr(app.classifier, "_post_chat", lambda *a: llm_reply)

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


def test_llm_http_request_shape(client, monkeypatch):
    """Goes through the real _post_chat/httpx code; only the network is faked."""
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1/")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.read().decode()
        content = ('{"category": "payment", "priority": "high", "summary": "Card declined", '
                   '"suggested_action": "Email the customer"}')
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    body = client.post("/webhook", json=make_event(), headers=HEADERS).json()

    assert body["classifier"] == "llm"
    assert body["triage"]["suggested_action"] == "Email the customer"
    assert seen["url"] == "https://llm.example/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-test"
    assert '"model":"test-model"' in seen["body"].replace(" ", "")
