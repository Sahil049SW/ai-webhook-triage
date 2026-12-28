"""In-process triage worker: one thread that drains 'received' events from SQLite.

SQLite is the queue, so a restart loses nothing: events still 'received' are picked
up on the next start, and events left 'processing' by a crash are requeued first.
"""
import logging
import threading

from app import db
from app.classifier import classify
from app.config import get_settings
from app.notifier import describe_exception, notify, sanitize_error
from app.schemas import WebhookEvent

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
POLL_SECONDS = 2.0  # safety net; new events wake the worker immediately


class Worker:
    def __init__(self) -> None:
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="triage-worker", daemon=True)

    def start(self) -> None:
        if requeued := db.reset_orphaned(get_settings().database_path):
            log.warning("Requeued %d event(s) interrupted by the last shutdown", requeued)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float) -> None:
        """Let the current event finish (up to timeout); unfinished work is requeued on next start."""
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout)
        if self._thread.is_alive():
            log.warning("Worker still busy after %.0fs; its event will be requeued on next start", timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()  # clear before checking, so a wake during run_once isn't lost
            try:
                worked = self.run_once()
            except Exception:
                log.exception("Worker loop error")
                worked = False
            if not worked:
                self._wake.wait(POLL_SECONDS)

    def run_once(self) -> bool:
        """Process the oldest queued event. Returns False when the queue is empty."""
        settings = get_settings()
        path = settings.database_path
        row = db.claim_next(path, MAX_ATTEMPTS)
        if row is None:
            return False

        event_id = row["id"]
        try:
            event = WebhookEvent.model_validate_json(row["raw_payload"])
            triage, used = classify(event, settings)
            alert_status = notify(event, triage, settings)
            db.mark_processed(path, event_id, triage, used, alert_status)
        except Exception as exc:
            error = sanitize_error(f"{type(exc).__name__}: {exc}")
            status = db.mark_attempt_failed(path, event_id, error, MAX_ATTEMPTS)
            log.error("Event %s attempt %s failed; now %s: %s",
                      event_id, row["attempts"], status, describe_exception(exc))
            return True

        log.info("Event %s processed: %s/%s via %s, alert %s",
                 event_id, triage.category, triage.priority, used, alert_status)
        return True
