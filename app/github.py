"""GitHub webhook adapter: signature check and payload shaping."""
import hashlib
import hmac
from typing import Any

from app.schemas import WebhookEvent

MAX_STRING = 500
MAX_ITEMS = 10
MAX_DEPTH = 6
DROP_KEYS = {"node_id", "url", "_links", "email", "installation", "enterprise"}


def signature_valid(secret: str, body: bytes, header: str | None) -> bool:
    """Check X-Hub-Signature-256 against the raw request body."""
    if not secret or not header:  # an unset secret must never validate: anyone can HMAC with an empty key
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.encode(), expected.encode())


def body_digest(body: bytes) -> str:
    """Stable deduplication key for a signed GitHub body."""
    return "gh-sha256:" + hashlib.sha256(body).hexdigest()


def _name_of(obj: dict) -> str | None:
    """Users and repositories appear as big nested objects; keep only their name."""
    for key in ("login", "full_name"):
        if isinstance(obj.get(key), str):
            return obj[key]
    return None


def _shrink_dict(obj: dict, depth: int) -> dict:
    out = {}
    for key, value in obj.items():
        if key in DROP_KEYS or key.endswith("_url") or value is None:
            continue
        shrunk = _shrink(value, depth + 1)
        if shrunk is not None and shrunk != {} and shrunk != []:
            out[key] = shrunk
    return out


def _shrink(value: Any, depth: int) -> Any:
    if isinstance(value, dict):
        if (name := _name_of(value)) is not None:
            return name
        return _shrink_dict(value, depth) if depth < MAX_DEPTH else None
    if isinstance(value, list):
        if depth >= MAX_DEPTH:
            return None
        return [_shrink(item, depth + 1) for item in value[:MAX_ITEMS]]
    if isinstance(value, str):
        return value[:MAX_STRING]
    return value


def to_event(delivery_id: str, event_name: str, body: dict) -> WebhookEvent:
    """Turn a GitHub delivery into the service's event envelope.

    GitHub payloads are mostly API URL boilerplate (a repository object alone is ~5 KB of
    it), which would crowd out the content in the LLM prompt and mislead the keyword rules.
    So the stored payload drops URLs, node ids and emails, reduces users and repositories
    to their names, and caps list and string sizes. The repository name goes into `source`.
    """
    repo = body.get("repository")
    full_name = repo.get("full_name") if isinstance(repo, dict) else None
    payload = _shrink_dict({k: v for k, v in body.items() if k != "repository"}, 0)
    return WebhookEvent(
        idempotency_key=delivery_id,
        source=f"github:{full_name}"[:100] if isinstance(full_name, str) else "github",
        event_type=event_name,
        payload=payload,
    )
