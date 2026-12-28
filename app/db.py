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
    body_digest      TEXT,                   -- authenticated GitHub body digest (nullable for generic events)
    status           TEXT NOT NULL,          -- received | processing | processed | failed
    attempts         INTEGER NOT NULL DEFAULT 0,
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
CREATE INDEX IF NOT EXISTS idx_events_status ON events (status, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_body_digest ON events (body_digest);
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
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
        if columns and "attempts" not in columns:  # database created before Phase 3
            conn.execute("ALTER TABLE events ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if columns and "body_digest" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN body_digest TEXT")
        conn.executescript(SCHEMA)


def insert_if_new(path: str, event: WebhookEvent, body_digest: str | None = None) -> tuple[int, bool]:
    """Record the event. Returns (event_id, is_new).

    Unique constraints on idempotency_key and body_digest make this the single point of
    deduplication, so concurrent or replayed deliveries cannot both be processed.
    """
    with closing(connect(path)) as conn, conn:
        cur = conn.execute(
            """INSERT INTO events (idempotency_key, body_digest, source, event_type, raw_payload, status, received_at)
               VALUES (?, ?, ?, ?, ?, 'received', ?)
               ON CONFLICT DO NOTHING""",
            (event.idempotency_key, body_digest, event.source, event.event_type,
             event.model_dump_json(), _now()),
        )
        if cur.rowcount == 1:
            return cur.lastrowid, True
        if body_digest is not None:
            row = conn.execute(
                "SELECT id FROM events WHERE idempotency_key = ? OR body_digest = ?",
                (event.idempotency_key, body_digest),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM events WHERE idempotency_key = ?", (event.idempotency_key,)
            ).fetchone()
        return row["id"], False


def reclaim_failed(path: str, event_id: int) -> bool:
    """Requeue a failed event when the sender delivers it again.

    An explicit resend is a deliberate new try, so the attempt count starts over.
    Atomic: only one concurrent retry can flip failed -> received.
    """
    with closing(connect(path)) as conn, conn:
        cur = conn.execute(
            """UPDATE events
               SET status = 'received', error = NULL, attempts = 0, processed_at = NULL,
                   category = NULL, priority = NULL, summary = NULL, suggested_action = NULL,
                   classifier = NULL, alert_status = NULL
               WHERE id = ? AND status = 'failed'""",
            (event_id,),
        )
        return cur.rowcount == 1


def reset_orphaned(path: str) -> int:
    """At startup, requeue events left in 'processing' by a process that died mid-triage."""
    with closing(connect(path)) as conn, conn:
        return conn.execute("UPDATE events SET status = 'received' WHERE status = 'processing'").rowcount


def claim_next(path: str, max_attempts: int) -> sqlite3.Row | None:
    """Move the oldest 'received' event to 'processing' and return it, or None if the queue is empty.

    Events that already used max_attempts are marked 'failed' instead, so a payload that
    crashes the process can't loop forever. Only one worker thread calls this.
    """
    with closing(connect(path)) as conn, conn:
        while True:
            row = conn.execute(
                "SELECT id, attempts FROM events WHERE status = 'received' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            if row["attempts"] >= max_attempts:
                conn.execute(
                    "UPDATE events SET status = 'failed', error = ?, processed_at = ? WHERE id = ?",
                    (f"gave up after {row['attempts']} attempts", _now(), row["id"]),
                )
                continue
            conn.execute(
                "UPDATE events SET status = 'processing', attempts = attempts + 1 WHERE id = ?",
                (row["id"],),
            )
            return conn.execute("SELECT * FROM events WHERE id = ?", (row["id"],)).fetchone()


def mark_processed(path: str, event_id: int, triage: Triage, classifier: str, alert_status: str) -> None:
    with closing(connect(path)) as conn, conn:
        conn.execute(
            """UPDATE events SET status = 'processed', category = ?, priority = ?, summary = ?,
               suggested_action = ?, classifier = ?, alert_status = ?, error = NULL, processed_at = ?
               WHERE id = ?""",
            (triage.category, triage.priority, triage.summary, triage.suggested_action,
             classifier, alert_status, _now(), event_id),
        )


def mark_attempt_failed(path: str, event_id: int, error: str, max_attempts: int) -> str:
    """Requeue after a processing error, or mark 'failed' once attempts run out. Returns the new status."""
    with closing(connect(path)) as conn, conn:
        conn.execute(
            """UPDATE events
               SET status = CASE WHEN attempts >= ? THEN 'failed' ELSE 'received' END,
                   error = ?,
                   processed_at = CASE WHEN attempts >= ? THEN ? ELSE processed_at END
               WHERE id = ?""",
            (max_attempts, error[:1000], max_attempts, _now(), event_id),
        )
        return conn.execute("SELECT status FROM events WHERE id = ?", (event_id,)).fetchone()["status"]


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
