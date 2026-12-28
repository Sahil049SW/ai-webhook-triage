import sqlite3

import pytest
from fastapi.testclient import TestClient

import app.main
from app.main import app as fastapi_app
from tests.helpers import HEADERS, make_event, post_and_wait


def test_health_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_health_reports_database_failure(client, monkeypatch):
    def broken(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(app.main.db, "ping", broken)

    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["status"] == "error"


def post_events(client, n):
    return [post_and_wait(client, make_event(f"evt-{i}")) for i in range(n)]


def test_events_newest_first_with_pagination(client):
    post_events(client, 3)

    page1 = client.get("/events", params={"limit": 2}, headers=HEADERS).json()
    page2 = client.get("/events", params={"limit": 2, "offset": 2}, headers=HEADERS).json()

    assert page1["total"] == 3
    assert [e["idempotency_key"] for e in page1["items"]] == ["evt-2", "evt-1"]
    assert [e["idempotency_key"] for e in page2["items"]] == ["evt-0"]

    item = page1["items"][0]
    assert item["status"] == "processed"
    assert item["classifier"] == "mock"
    assert item["triage"]["category"] == "payment"
    assert item["payload"]["customer"] == "cus_123"


def test_events_accepts_read_key_when_configured(client, monkeypatch):
    monkeypatch.setenv("EVENTS_READ_KEY", "reader")
    post_events(client, 1)

    resp = client.get("/events", headers={"X-Read-Key": "reader"})

    assert resp.status_code == 200
    assert resp.json()["total"] == 1


@pytest.mark.parametrize("headers", [
    {},
    {"X-Webhook-Secret": "wrong"},
    {"X-Read-Key": "anything"},  # EVENTS_READ_KEY is unset in tests
    {"X-Read-Key": ""},          # an empty key must never match an unset one
], ids=["none", "wrong-secret", "read-key-disabled", "empty-read-key"])
def test_events_rejects_unauthorised_reads(client, headers):
    assert client.get("/events", headers=headers).status_code == 401


def test_read_key_cannot_post_webhooks(client, monkeypatch):
    monkeypatch.setenv("EVENTS_READ_KEY", "reader")
    assert client.post("/webhook", json=make_event(), headers={"X-Read-Key": "reader"}).status_code == 401


def test_get_single_event(client):
    [created] = post_events(client, 1)

    resp = client.get(f"/events/{created['id']}", headers=HEADERS)

    assert resp.status_code == 200
    assert resp.json() == created
    assert resp.json()["triage"]["category"] == "payment"


def test_get_unknown_event_is_404(client):
    assert client.get("/events/999", headers=HEADERS).status_code == 404


def test_get_single_event_requires_auth(client):
    [created] = post_events(client, 1)
    assert client.get(f"/events/{created['id']}").status_code == 401


def test_health_reports_stopped_worker(client):
    client.app.state.worker.stop(timeout=5)
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "worker stopped"


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}])
def test_events_validates_paging(client, params):
    assert client.get("/events", params=params, headers=HEADERS).status_code == 422


@pytest.mark.parametrize("name,value", [
    ("ALERT_WEBHOOK_URL", "ftp://hooks.example/x"),
    ("ALERT_WEBHOOK_URL", "https://user:pass@hooks.example/x"),
    ("LLM_BASE_URL", "http://"),
])
def test_startup_rejects_invalid_urls(app_env, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError):
        with TestClient(fastapi_app):
            pass


@pytest.mark.parametrize("secret", ["change-me", "CHANGEME", "secret", "replace-me"])
def test_startup_rejects_placeholder_webhook_secret(app_env, monkeypatch, secret):
    monkeypatch.setenv("WEBHOOK_SECRET", secret)
    with pytest.raises(RuntimeError):
        with TestClient(fastapi_app):
            pass
