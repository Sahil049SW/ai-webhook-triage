"""Restart recovery: events left behind by a dead process are triaged on the next start."""
import json
import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient

import app.worker
from app import db
from app.main import app as fastapi_app
from tests.helpers import HEADERS, make_event, rows, wait_for

PHASE2_SCHEMA = """
CREATE TABLE events (
    id INTEGER PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, source TEXT NOT NULL,
    event_type TEXT NOT NULL, raw_payload TEXT NOT NULL, status TEXT NOT NULL,
    category TEXT, priority TEXT, summary TEXT, suggested_action TEXT, classifier TEXT,
    alert_status TEXT, error TEXT, received_at TEXT NOT NULL, processed_at TEXT
);
"""


def seed(db_path, key, status, attempts=None):
    """Insert an event row directly, as a crashed process would have left it."""
    event = make_event(key)
    columns = "idempotency_key, source, event_type, raw_payload, status, received_at"
    values = [key, event["source"], event["event_type"], json.dumps(event), status, "2026-12-14T00:00:00+00:00"]
    if attempts is not None:
        columns += ", attempts"
        values.append(attempts)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        cur = conn.execute(f"INSERT INTO events ({columns}) VALUES ({', '.join('?' * len(values))})", values)
        return cur.lastrowid


def test_interrupted_and_queued_events_are_processed_after_restart(app_env, db_path):
    db.init_db(db_path)
    interrupted = seed(db_path, "was-processing", "processing", attempts=1)
    queued = seed(db_path, "was-queued", "received")

    with TestClient(fastapi_app) as client:
        first = wait_for(client, interrupted)
        second = wait_for(client, queued)

    assert first["status"] == second["status"] == "processed"
    assert first["attempts"] == 2  # the interrupted attempt counts
    assert second["attempts"] == 1
    assert first["triage"]["category"] == "payment"


def test_event_that_keeps_crashing_the_process_is_given_up(app_env, db_path, monkeypatch):
    calls = []
    monkeypatch.setattr(app.worker, "classify", lambda *a: calls.append(1))
    db.init_db(db_path)
    poison = seed(db_path, "poison", "processing", attempts=app.worker.MAX_ATTEMPTS)

    with TestClient(fastapi_app) as client:
        record = wait_for(client, poison)

    assert record["status"] == "failed"
    assert record["error"] == f"gave up after {app.worker.MAX_ATTEMPTS} attempts"
    assert calls == []


def test_phase2_database_is_migrated_and_its_stuck_event_recovered(app_env, db_path):
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.executescript(PHASE2_SCHEMA)
    stuck = seed(db_path, "phase2-stuck", "received")

    with TestClient(fastapi_app) as client:
        record = wait_for(client, stuck)
        new = client.post("/webhook", json=make_event("after-upgrade"), headers=HEADERS)
        wait_for(client, new.json()["event_id"])

    assert record["status"] == "processed"
    assert record["attempts"] == 1
    assert new.status_code == 202
    assert [r["status"] for r in rows(db_path)] == ["processed", "processed"]
