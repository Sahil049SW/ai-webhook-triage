import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app.schemas import Triage, WebhookEvent

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id               INTEGER PRIMARY KEY,   -- no AUTOINCREMENT: duplicates do not burn ids
    idempotency_key  TEXT NOT NULL UNIQUE,
    source           TEXT NOT NULL,
    event_type       TEXT NOT NULL,
    raw_payload      TEXT NOT NULL,
    status           TEXT NOT NULL,          -- received | processed | failed
    category         TEXT,
    priority         TEXT,
    summary          TEXT,
    suggested_action TEXT,
    classifier       TEXT,                   -- mock | llm | fallback
    alert_status     TEXT,                   -- logged | sent | skipped | failed
    error            TEXT,
    received_at      TEXT NOT NULL,
    processed_at     TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)


def insert_if_new(path: str, event: WebhookEvent) -> tuple[int, bool]:
    """Record the event. Returns (event_id, is_new).

    The UNIQUE constraint makes this the single point of deduplication, so two
    concurrent deliveries of the same key cannot both be processed.
    """
    with closing(connect(path)) as conn, conn:
        cur = conn.execute(
            """INSERT INTO events (idempotency_key, source, event_type, raw_payload, status, received_at)
               VALUES (?, ?, ?, ?, 'received', ?)
               ON CONFLICT(idempotency_key) DO NOTHING""",
            (event.idempotency_key, event.source, event.event_type, event.model_dump_json(), _now()),
        )
        if cur.rowcount == 1:
            return cur.lastrowid, True
        row = conn.execute(
            "SELECT id FROM events WHERE idempotency_key = ?", (event.idempotency_key,)
        ).fetchone()
        return row["id"], False


def reclaim_failed(path: str, event_id: int) -> bool:
    """Let a retried delivery reprocess an event whose first attempt failed.

    Atomic: only one concurrent retry can flip failed -> received.
    """
    with closing(connect(path)) as conn, conn:
        cur = conn.execute(
            "UPDATE events SET status = 'received', error = NULL WHERE id = ? AND status = 'failed'",
            (event_id,),
        )
        return cur.rowcount == 1


def mark_processed(path: str, event_id: int, triage: Triage, classifier: str, alert_status: str) -> None:
    with closing(connect(path)) as conn, conn:
        conn.execute(
            """UPDATE events SET status = 'processed', category = ?, priority = ?, summary = ?,
               suggested_action = ?, classifier = ?, alert_status = ?, processed_at = ?
               WHERE id = ?""",
            (triage.category, triage.priority, triage.summary, triage.suggested_action,
             classifier, alert_status, _now(), event_id),
        )


def mark_failed(path: str, event_id: int, error: str) -> None:
    with closing(connect(path)) as conn, conn:
        conn.execute(
            "UPDATE events SET status = 'failed', error = ?, processed_at = ? WHERE id = ?",
            (error[:1000], _now(), event_id),
        )


def get_event(path: str, event_id: int) -> sqlite3.Row | None:
    with closing(connect(path)) as conn:
        return conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()


def ping(path: str) -> None:
    """Raise sqlite3.Error if the events table can't be read."""
    with closing(connect(path)) as conn:
        conn.execute("SELECT 1 FROM events LIMIT 1").fetchall()


def list_events(path: str, limit: int, offset: int) -> tuple[list[sqlite3.Row], int]:
    """Newest first. Returns (rows, total_count)."""
    with closing(connect(path)) as conn:
        total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()
        return rows, total
