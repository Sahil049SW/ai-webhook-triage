import sqlite3
import time

SECRET = "test-secret"
HEADERS = {"X-Webhook-Secret": SECRET}

VALID_TRIAGE_JSON = ('{"category": "payment", "priority": "high", "summary": "Card declined", '
                     '"suggested_action": "Email the customer"}')


def make_event(key="evt-1", **overrides):
    event = {
        "idempotency_key": key,
        "source": "stripe",
        "event_type": "invoice.payment_failed",
        "payload": {"customer": "cus_123", "amount": 4900, "message": "Card declined for invoice INV-42"},
    }
    event.update(overrides)
    return event


def rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM events").fetchall()
    finally:
        conn.close()


def wait_for(client, event_id, until=("processed", "failed"), headers=HEADERS, timeout=3.0):
    """Poll GET /events/{id} until the event reaches one of the `until` statuses."""
    deadline = time.monotonic() + timeout
    while True:
        record = client.get(f"/events/{event_id}", headers=headers).json()
        if record["status"] in until:
            return record
        if time.monotonic() > deadline:
            raise AssertionError(f"event {event_id} still {record['status']} after {timeout}s")
        time.sleep(0.02)


def post_and_wait(client, event, headers=HEADERS):
    """POST a new event, check the 202, then return its final record."""
    resp = client.post("/webhook", json=event, headers=headers)
    assert resp.status_code == 202, resp.text
    return wait_for(client, resp.json()["event_id"])
