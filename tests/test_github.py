import json
import urllib.parse

import httpx
import pytest

import app.main
from app.classifier import MAX_PROMPT_CHARS
from app.github import MAX_DEPTH, to_event
from app.schemas import WebhookEvent
from tests.helpers import (GITHUB_SECRET, HEADERS, VALID_TRIAGE_JSON, count_classify_calls, github_headers,
                           make_event, post_github, push_with_commit, rows, sign, wait_for,
                           workflow_run_failure)


def test_valid_signature_is_queued_and_triaged(client, db_path):
    resp, _ = post_github(client, workflow_run_failure(), delivery="delivery-1")

    assert resp.status_code == 202
    assert resp.json()["status"] == "received"
    record = wait_for(client, resp.json()["event_id"])
    assert record["status"] == "processed"
    assert record["idempotency_key"] == "delivery-1"
    assert record["event_type"] == "workflow_run"
    assert record["source"] == "github:acme/api"
    assert record["triage"]["category"] == "incident"
    assert "Bump API client to v2.4" in record["triage"]["summary"]


def test_github_boilerplate_does_not_make_events_look_like_payments(client):
    """GitHub's repository object has subscription_url, and the rules treat "subscription" as a payment word."""
    event = to_event("d", "workflow_run", workflow_run_failure())
    raw_text = json.dumps(workflow_run_failure())
    assert "subscription" in raw_text  # the trap is really in the raw payload
    assert "subscription" not in json.dumps(event.payload)

    resp, _ = post_github(client, workflow_run_failure())
    assert wait_for(client, resp.json()["event_id"])["triage"]["category"] != "payment"


def test_stored_payload_is_compact(client):
    resp, raw = post_github(client, workflow_run_failure())
    payload = wait_for(client, resp.json()["event_id"])["payload"]
    text = json.dumps(payload)

    assert len(text) < len(raw) / 4
    assert "http" not in text  # API urls, html urls and avatars are gone
    assert "node_id" not in text and "repository" not in payload
    assert payload["sender"] == "octocat"  # user objects are reduced to the login
    assert payload["workflow_run"]["actor"] == "octocat"
    assert payload["workflow_run"]["conclusion"] == "failure"  # the content survives
    assert payload["workflow_run"]["head_repository"] == "acme/api"


def test_commit_message_reaches_the_llm_prompt(client, monkeypatch, fake_llm):
    """On a raw push payload the 4000-char prompt limit cuts off before the commits."""
    body = push_with_commit("Fix flaky retry in worker")
    raw_prompt = WebhookEvent(**make_event("x", payload=body)).model_dump_json()
    assert "Fix flaky retry" not in raw_prompt[:MAX_PROMPT_CHARS]  # the problem is real without compaction

    monkeypatch.setenv("MOCK_MODE", "false")
    seen = fake_llm(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": VALID_TRIAGE_JSON}}]}))

    resp, _ = post_github(client, body, event="push")
    record = wait_for(client, resp.json()["event_id"])

    assert record["classifier"] == "llm"
    [request] = seen
    prompt = request.content.decode()
    assert "Fix flaky retry in worker" in prompt
    assert "octocat@example.com" not in prompt  # emails are not sent to the LLM


@pytest.mark.parametrize("override", [
    {"X-Hub-Signature-256": "sha256=" + "0" * 64},
    {"X-Hub-Signature-256": sign(b"{}", "other-secret")},
    {"X-Hub-Signature-256": "sha1=" + "0" * 40},
    {"X-Hub-Signature-256": "not-a-signature"},
    {"X-Hub-Signature-256": "sha256=café".encode("latin-1")},  # non-ASCII must be a 401, not a crash
], ids=["wrong", "wrong-secret", "sha1", "garbage", "non-ascii"])
def test_invalid_signature_is_rejected(client, db_path, override):
    resp, _ = post_github(client, workflow_run_failure(), **override)

    assert resp.status_code == 401
    assert rows(db_path) == []


def test_missing_signature_is_rejected_even_with_the_webhook_secret(client, db_path):
    raw = json.dumps(workflow_run_failure()).encode()
    headers = {k: v for k, v in github_headers(raw).items() if k != "X-Hub-Signature-256"}

    resp = client.post("/webhook/github", content=raw, headers={**headers, **HEADERS})

    assert resp.status_code == 401
    assert rows(db_path) == []


def test_body_changed_after_signing_is_rejected(client, db_path):
    signed = json.dumps(workflow_run_failure()).encode()
    tampered = signed.replace(b"failure", b"success")

    resp = client.post("/webhook/github", content=tampered, headers=github_headers(signed))

    assert resp.status_code == 401
    assert rows(db_path) == []


def test_duplicate_delivery_returns_200_without_reprocessing(client, db_path, monkeypatch):
    calls = count_classify_calls(monkeypatch)

    first, _ = post_github(client, workflow_run_failure(), delivery="same-delivery")
    record = wait_for(client, first.json()["event_id"])
    second, _ = post_github(client, workflow_run_failure(), delivery="same-delivery")

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert second.json()["triage"] == record["triage"]
    assert len(calls) == 1
    assert len(rows(db_path)) == 1


def test_replay_with_different_delivery_header_is_deduplicated(client, db_path):
    first, raw = post_github(client, workflow_run_failure(), delivery="delivery-original")
    second = client.post("/webhook/github", content=raw,
                         headers=github_headers(raw, delivery="delivery-forged"))

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert len(rows(db_path)) == 1


def test_endpoint_is_disabled_without_a_secret(client, monkeypatch, db_path):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "")

    # Anyone can compute an HMAC with an empty key, so a "valid" signature from one must still be refused.
    raw = json.dumps(workflow_run_failure()).encode()
    resp = client.post("/webhook/github", content=raw, headers=github_headers(raw, secret=""))

    assert resp.status_code == 404
    assert rows(db_path) == []


def test_ping_is_answered_but_not_queued(client, db_path):
    resp, _ = post_github(client, {"zen": "Keep it logically awesome.", "hook_id": 1}, event="ping")

    assert resp.status_code == 200
    assert resp.json() == {"status": "pong"}
    assert rows(db_path) == []


def test_missing_delivery_header_is_400(client, db_path):
    raw = json.dumps(workflow_run_failure()).encode()
    headers = {k: v for k, v in github_headers(raw).items() if k != "X-GitHub-Delivery"}

    resp = client.post("/webhook/github", content=raw, headers=headers)

    assert resp.status_code == 400
    assert rows(db_path) == []


def test_form_encoded_body_is_415(client, db_path):
    raw = ("payload=" + urllib.parse.quote(json.dumps(workflow_run_failure()))).encode()
    headers = {**github_headers(raw), "Content-Type": "application/x-www-form-urlencoded"}

    resp = client.post("/webhook/github", content=raw, headers=headers)

    assert resp.status_code == 415
    assert "application/json" in resp.json()["detail"]
    assert rows(db_path) == []


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2, 3]"], ids=["not-json", "not-an-object"])
def test_unusable_body_is_400(client, db_path, raw):
    resp = client.post("/webhook/github", content=raw, headers=github_headers(raw))

    assert resp.status_code == 400
    assert rows(db_path) == []


def test_generic_endpoint_does_not_accept_github_signatures(client, db_path):
    raw = json.dumps(make_event()).encode()
    resp = client.post("/webhook", content=raw, headers={"X-Hub-Signature-256": sign(raw),
                                                          "Content-Type": "application/json"})
    assert resp.status_code == 401
    assert rows(db_path) == []


def test_deeply_nested_list_is_shrunk_to_depth_limit():
    value = "leaf"
    for _ in range(MAX_DEPTH + 4):
        value = [value]
    event = to_event("d", "push", {"nested": value})
    depth = 0
    nested = event.payload["nested"]
    while isinstance(nested, list):
        depth += 1
        nested = nested[0] if nested else None
    assert depth < MAX_DEPTH


def test_recursion_error_in_github_payload_is_400(client, db_path, monkeypatch):
    def too_deep(*args, **kwargs):
        raise RecursionError("too deep")

    monkeypatch.setattr(app.main.github, "to_event", too_deep)
    raw = json.dumps({"nested": [0]}).encode()
    resp = client.post("/webhook/github", content=raw, headers=github_headers(raw))
    assert resp.status_code == 400
    assert "RecursionError" in resp.json()["detail"]
    assert rows(db_path) == []
