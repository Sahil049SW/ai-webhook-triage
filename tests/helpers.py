import hashlib
import hmac
import json
import sqlite3
import time

import app.worker

SECRET = "test-secret"
GITHUB_SECRET = "gh-test-secret"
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


def wait_for(client, event_id, until=("processed", "failed"), headers=HEADERS, timeout=10.0):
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


def count_classify_calls(monkeypatch, before=None):
    """Wrap the worker's classify; optionally run `before(call_number)` first. Returns the call list."""
    calls = []
    real_classify = app.worker.classify

    def wrapper(*args):
        calls.append(1)
        if before:
            before(len(calls))
        return real_classify(*args)

    monkeypatch.setattr(app.worker, "classify", wrapper)
    return calls


def sign(body: bytes, secret: str = GITHUB_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def github_user(login="octocat", user_id=3):
    """A user object with the field set GitHub includes for senders, owners and actors."""
    user = {"login": login, "id": user_id, "node_id": f"U_{user_id}", "gravatar_id": "", "type": "User",
            "site_admin": False, "user_view_type": "public"}
    for name in ("avatar", "", "html", "followers", "following", "gists", "starred", "subscriptions",
                 "organizations", "repos", "events", "received_events"):
        user[f"{name}_url" if name else "url"] = f"https://api.github.com/users/{login}/{name}"
    return user


def github_repo(full_name="acme/api"):
    """A repository object shaped like GitHub's: a few useful fields buried in API URL templates."""
    owner = full_name.split("/")[0]
    repo = {
        "id": 1, "node_id": "R_kgDOabc", "name": full_name.split("/")[1], "full_name": full_name,
        "private": True, "description": "Internal API", "default_branch": "main",
        "owner": github_user(owner, 2), "license": {"key": "mit", "name": "MIT License", "spdx_id": "MIT",
                                                    "url": "https://api.github.com/licenses/mit"},
        "topics": [], "visibility": "private", "forks": 0, "watchers": 3, "open_issues": 4,
        "permissions": {"admin": True, "push": True, "pull": True},
        "html_url": f"https://github.com/{full_name}",
        "subscription_url": f"https://api.github.com/repos/{full_name}/subscription",
    }
    for name in ("forks", "keys", "collaborators", "teams", "hooks", "issue_events", "events", "assignees",
                 "branches", "tags", "blobs", "git_tags", "git_refs", "trees", "statuses", "languages",
                 "stargazers", "contributors", "subscribers", "commits", "git_commits", "comments",
                 "issue_comment", "contents", "compare", "merges", "archive", "downloads", "issues",
                 "pulls", "milestones", "notifications", "labels", "releases", "deployments"):
        repo[f"{name}_url"] = f"https://api.github.com/repos/{full_name}/{name}{{/number}}"
    return repo


def github_sender():
    return github_user("octocat", 3)


def workflow_run_failure():
    return {
        "action": "completed",
        "workflow_run": {
            "id": 9001, "name": "CI", "node_id": "WFR_kwLO", "head_branch": "main", "run_number": 42,
            "display_title": "Bump API client to v2.4", "event": "push", "status": "completed",
            "conclusion": "failure", "url": "https://api.github.com/repos/acme/api/actions/runs/9001",
            "html_url": "https://github.com/acme/api/actions/runs/9001",
            "actor": github_sender(), "repository": github_repo(), "head_repository": github_repo(),
        },
        "repository": github_repo(),
        "sender": github_sender(),
    }


def push_with_commit(message="Fix flaky retry in worker"):
    return {
        "ref": "refs/heads/main", "before": "a" * 40, "after": "b" * 40,
        "repository": github_repo(), "pusher": {"name": "octocat", "email": "octocat@example.com"},
        "sender": github_sender(),
        "commits": [{"id": "b" * 40, "message": message,
                     "author": {"name": "Octo Cat", "email": "octocat@example.com", "username": "octocat"}}],
        "head_commit": {"id": "b" * 40, "message": message,
                        "author": {"name": "Octo Cat", "email": "octocat@example.com"}},
    }


def github_headers(raw: bytes, delivery="d-1", event="workflow_run", secret=GITHUB_SECRET):
    return {"X-Hub-Signature-256": sign(raw, secret), "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event, "Content-Type": "application/json"}


def post_github(client, body, delivery="d-1", event="workflow_run", **header_overrides):
    """POST a GitHub-style delivery, signing exactly the bytes sent. Returns (response, raw_bytes)."""
    raw = json.dumps(body).encode()
    headers = {**github_headers(raw, delivery, event), **header_overrides}
    return client.post("/webhook/github", content=raw, headers=headers), raw
