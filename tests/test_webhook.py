import json
import logging
import sqlite3
import threading
from contextlib import closing

import httpx
import pytest

import app.classifier
import app.worker
from app import db
from app.main import MAX_BODY_BYTES
from app.schemas import WebhookEvent
from tests.helpers import (HEADERS, VALID_TRIAGE_JSON, count_classify_calls, make_event,
                           post_and_wait, rows, wait_for)


def test_new_event_returns_202_then_is_triaged(client, db_path):
    resp = client.post("/webhook", json=make_event(), headers=HEADERS)

    assert resp.status_code == 202
    body = resp.json()
    assert body["duplicate"] is False
    assert body["status"] == "received"
    assert body["status_url"] == f"/events/{body['event_id']}"
    assert body["triage"] is None

    record = wait_for(client, body["event_id"])
    assert record["status"] == "processed"
    assert record["attempts"] == 1
    assert record["classifier"] == "mock"
    assert record["alert_status"] == "logged"
    assert record["triage"]["category"] == "payment"
    assert record["triage"]["priority"] == "high"  # "failed"/"declined" escalate payments
    assert "Card declined" in record["triage"]["summary"]

    [row] = rows(db_path)
    assert '"cus_123"' in row["raw_payload"]


def test_duplicate_while_queued_and_after_processing(client, db_path, monkeypatch):
    release = threading.Event()
    calls = count_classify_calls(monkeypatch, before=lambda n: release.wait(3))

    first = client.post("/webhook", json=make_event("dup-1"), headers=HEADERS)
    while_busy = client.post("/webhook", json=make_event("dup-1"), headers=HEADERS)
    release.set()
    record = wait_for(client, first.json()["event_id"])
    after = client.post("/webhook", json=make_event("dup-1"), headers=HEADERS)

    assert first.status_code == 202
    assert while_busy.status_code == 200
    assert while_busy.json()["duplicate"] is True
    assert while_busy.json()["status"] in ("received", "processing")
    assert while_busy.json()["triage"] is None
    assert after.status_code == 200
    assert after.json()["duplicate"] is True
    assert after.json()["triage"] == record["triage"]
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


@pytest.mark.parametrize("path", ["/webhook", "/webhook/github"])
def test_oversized_body_returns_413(client, db_path, path):
    resp = client.post(
        path,
        content=b"x" * (MAX_BODY_BYTES + 1),
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    assert resp.json() == {"detail": "Request body too large"}
    assert rows(db_path) == []


def test_streamed_oversized_body_returns_413(client, db_path):
    def chunks():
        yield b"x" * (MAX_BODY_BYTES - 10)
        yield b"x" * 20

    resp = client.post("/webhook", content=chunks(),
                       headers={**HEADERS, "Content-Type": "application/json"})
    assert resp.status_code == 413
    assert rows(db_path) == []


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

    record = post_and_wait(client, make_event())

    assert record["classifier"] == "fallback"
    assert record["triage"]["category"] == "payment"  # same result as the rule-based classifier
    assert record["alert_status"] == "skipped"  # live mode, no ALERT_WEBHOOK_URL


def test_llm_response_is_used_when_valid(client, monkeypatch):
    monkeypatch.setenv("MOCK_MODE", "false")
    llm_reply = ('```json\n{"category": "incident", "priority": "critical", '
                 '"summary": "Billing service is down", "suggested_action": "Page on-call"}\n```')
    monkeypatch.setattr(app.classifier, "_post_chat", lambda *a, **k: llm_reply)

    record = post_and_wait(client, make_event())

    assert record["classifier"] == "llm"
    assert record["triage"] == {"category": "incident", "priority": "critical",
                                "summary": "Billing service is down", "suggested_action": "Page on-call"}


def test_processing_error_is_retried_by_the_worker(client, monkeypatch):
    def fail_first(n):
        if n == 1:
            raise RuntimeError("disk full")

    calls = count_classify_calls(monkeypatch, before=fail_first)

    record = post_and_wait(client, make_event())

    assert record["status"] == "processed"
    assert record["error"] is None
    assert record["attempts"] == 2
    assert len(calls) == 2


def test_worker_error_redacts_secret_url(client, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("POST failed for https://hooks.slack.com/services/T000/B000/SECRET")

    monkeypatch.setattr(app.worker, "classify", fail)
    with caplog.at_level(logging.INFO):
        record = post_and_wait(client, make_event("redact-error"))

    assert record["status"] == "failed"
    assert record["error"] == "RuntimeError: POST failed for <url>"
    assert "SECRET" not in caplog.text


def test_reclaim_failed_clears_stale_audit_fields(db_path):
    db.init_db(db_path)
    event_id, is_new = db.insert_if_new(db_path, WebhookEvent(**make_event("reclaim-stale")))
    assert is_new
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """UPDATE events SET status = 'failed', error = 'old error',
               processed_at = '2026-01-01T00:00:00+00:00', category = 'payment',
               priority = 'high', summary = 'old summary', suggested_action = 'old action',
               classifier = 'llm', alert_status = 'sent' WHERE id = ?""",
            (event_id,),
        )
    assert db.reclaim_failed(db_path, event_id) is True
    [row] = rows(db_path)
    assert row["status"] == "received"
    assert row["error"] is None
    assert row["processed_at"] is None
    for column in ("category", "priority", "summary", "suggested_action", "classifier", "alert_status"):
        assert row[column] is None


def test_event_fails_after_max_attempts_and_resend_requeues_it(client, monkeypatch):
    def fail_three_times(n):
        if n <= app.worker.MAX_ATTEMPTS:
            raise RuntimeError("disk full")

    calls = count_classify_calls(monkeypatch, before=fail_three_times)

    failed = post_and_wait(client, make_event("retry-1"))
    resent = client.post("/webhook", json=make_event("retry-1"), headers=HEADERS)
    record = wait_for(client, failed["id"])

    assert failed["status"] == "failed"
    assert failed["attempts"] == app.worker.MAX_ATTEMPTS
    assert "disk full" in failed["error"]
    assert resent.status_code == 202  # a failed event is requeued, not treated as a duplicate
    assert resent.json()["duplicate"] is False
    assert record["status"] == "processed"
    assert record["error"] is None
    assert len(calls) == app.worker.MAX_ATTEMPTS + 1


def test_llm_http_request_shape(client, monkeypatch, fake_llm):
    """Goes through the real _post_chat/httpx code; only the network is faked."""
    monkeypatch.setenv("MOCK_MODE", "false")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1/")  # trailing slash is stripped
    seen = fake_llm(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": VALID_TRIAGE_JSON}}]}))

    record = post_and_wait(client, make_event())

    assert record["classifier"] == "llm"
    assert record["triage"]["suggested_action"] == "Email the customer"
    [request] = seen
    sent = json.loads(request.content)
    assert str(request.url) == "https://llm.example/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    assert sent["model"] == "test-model"
    assert sent["response_format"] == {"type": "json_object"}
