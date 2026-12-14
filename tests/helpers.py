import sqlite3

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
