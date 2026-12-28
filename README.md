# ai-webhook-triage

[![CI](https://github.com/Sahil049SW/ai-webhook-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/Sahil049SW/ai-webhook-triage/actions/workflows/ci.yml)

**▶ [Watch the 2-minute demo](https://youtu.be/9Ybl2W1Zg9w):** a clean start, `202` with background LLM triage, a duplicate delivery ignored, a signed GitHub webhook and a forged one rejected, recovery from `SIGKILL` mid-triage, and the audit trail.

A small FastAPI service that receives webhooks from tools like Stripe, GitHub or Datadog, deduplicates every delivery by `idempotency_key` and triages each event once. It has an LLM label each event with a category, priority, summary and next action, records everything in SQLite and posts an alert to Slack or Discord.

`POST /webhook` answers `202 Accepted` in milliseconds and triage happens in a background worker, so a slow LLM never makes the sender time out. If the LLM is slow, down or returns something unusable, the event is still triaged by deterministic rules. The result says which path was used.

**Input formats.** GitHub can call `POST /webhook/github` directly: it verifies GitHub's `X-Hub-Signature-256` signature, so [no relay is needed](#7-receive-a-github-webhook). Everything else goes to `POST /webhook`, which takes one JSON envelope, `{idempotency_key, source, event_type, payload}`, and needs an `X-Webhook-Secret` header. Stripe can't send either, so put a small relay in front of this service: your own forwarding code or an automation step (n8n, Zapier, Make). The relay puts the provider's event id in `idempotency_key` and its body in `payload`.

## The problem

Webhooks fail in ordinary ways, and each failure costs a small team time:

- **Providers retry.** Stripe, GitHub and most others resend an event when your endpoint is slow or returns an error. Without deduplication, one failed payment pages the on-call engineer three times.
- **LLM calls fail.** Timeouts, rate limits, outages and malformed JSON all happen. If triage depends on the model, events get dropped or the pipeline stalls.
- **Nobody can see what happened.** When an alert is missed, you need to know whether the event arrived, how it was classified and whether the alert went out.

This service handles each of these:

| Concern | What it does |
|---|---|
| Duplicate deliveries | A database `UNIQUE` constraint on `idempotency_key`. A repeat returns `200` with the stored result and is not processed again. |
| LLM failure | Falls back to a rule-based classifier on any timeout, HTTP error or invalid response. Every response says `classifier: "llm"`, `"mock"` or `"fallback"`. |
| Provider quirks | If a provider rejects `response_format: json_object`, it retries once without it and extracts the JSON from the text reply. |
| Audit trail | The raw event, triage, classifier used, alert status and timestamps are stored in SQLite and readable via `GET /events`. |
| Slow LLM vs. sender timeouts | The event is stored and the sender gets `202` straight away. A background worker does the triage; poll `GET /events/{id}` for the result. |
| Crashes and restarts | SQLite is the queue. Events that were queued or mid-triage when the process died are picked up again on the next start. |
| Failed processing | The worker retries an event up to 3 times, then marks it `failed`. If the sender delivers a failed event again, it's queued again instead of being treated as a duplicate. |

## How it works

```mermaid
flowchart TD
    P["Webhook sender"] -->|"POST /webhook<br/>X-Webhook-Secret"| S{"Secret valid?"}
    S -->|no| E401["401"]
    S -->|yes| I{"idempotency_key<br/>already stored?"}
    I -->|"yes"| DUP["200 duplicate: true<br/>current state returned"]
    I -->|"new, or earlier attempt failed"| Q[("SQLite queue<br/>status=received")]
    Q --> ACK["202 Accepted<br/>status_url: /events/{id}"]
    Q -.->|"wake"| W["Background worker<br/>status=processing"]
    W --> MODE{"MOCK_MODE"}
    MODE -->|true| RULES["Rule-based classifier<br/>classifier: mock"]
    MODE -->|false| LLM["LLM via OpenAI-compatible API<br/>classifier: llm"]
    LLM -->|"timeout, HTTP error,<br/>invalid JSON"| FB["Rule-based classifier<br/>classifier: fallback"]
    RULES --> ALERT["Slack / Discord alert<br/>(only logged in mock mode)"]
    LLM --> ALERT
    FB --> ALERT
    ALERT --> DONE[("SQLite<br/>triage, alert_status, status=processed")]
    C["Client / dashboard"] -->|"GET /events/{id}"| DONE
```

`POST /webhook/github` joins the same flow at the top. It checks `X-Hub-Signature-256` instead of `X-Webhook-Secret` and reshapes the GitHub payload first.

The worker is one thread inside the API process, not a separate service. It's woken as soon as an event is stored, and checks for leftover work every 2 seconds. On startup, events still marked `processing` were interrupted by a crash or kill, so they go back to `received` and are processed again.

## Quickstart

The default `.env` runs in mock mode, with no API key and no network calls. Set a real `WEBHOOK_SECRET`; placeholder values are rejected at startup.

**Local (Python 3.12)**

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
sed -i.bak "s/^WEBHOOK_SECRET=.*/WEBHOOK_SECRET=$(openssl rand -hex 24)/" .env
.venv/bin/uvicorn app.main:app --reload
```

**Docker**

```bash
cp .env.example .env
sed -i.bak "s/^WEBHOOK_SECRET=.*/WEBHOOK_SECRET=$(openssl rand -hex 24)/" .env
docker compose up --build
```

Both serve on `http://localhost:8000`. In Docker, the database lives in the `triage-data` volume and survives restarts. The server refuses to start with an empty or known placeholder `WEBHOOK_SECRET`.

## Try it

The examples read `$WEBHOOK_SECRET` from your shell. Export the secret you generated in `.env` first (`export WEBHOOK_SECRET=...`). The responses shown are real output from this service. Each event takes two calls: `POST /webhook` queues it and returns `202`, and `GET /events/{id}` shows the result once the worker is done, usually within milliseconds in mock mode and about 1–2 seconds with a real LLM.

### 1. Triage an event (`classifier: "mock"`)

```bash
curl -s -X POST localhost:8000/webhook \
  -H "X-Webhook-Secret: $WEBHOOK_SECRET" -H 'Content-Type: application/json' \
  -d '{"idempotency_key": "evt_1QxStripe001", "source": "stripe", "event_type": "invoice.payment_failed",
       "payload": {"customer": "cus_Nf3k", "amount_due": 4900, "message": "Card declined for invoice INV-1042"}}'
```

`202 Accepted`:

```json
{"event_id": 1, "duplicate": false, "status": "received", "status_url": "/events/1", "classifier": null, "alert_status": null, "triage": null}
```

Fetch the result:

```bash
curl -s localhost:8000/events/1 -H "X-Webhook-Secret: $WEBHOOK_SECRET"
```

```json
{
  "id": 1,
  "idempotency_key": "evt_1QxStripe001",
  "source": "stripe",
  "event_type": "invoice.payment_failed",
  "status": "processed",
  "attempts": 1,
  "classifier": "mock",
  "alert_status": "logged",
  "triage": {
    "category": "payment",
    "priority": "high",
    "summary": "payment event 'invoice.payment_failed' from stripe: Card declined for invoice INV-1042",
    "suggested_action": "Check the payment record in the billing dashboard and contact the customer if it failed."
  },
  "error": null,
  "received_at": "2026-12-14T07:07:31.543711+00:00",
  "processed_at": "2026-12-14T07:07:31.558973+00:00",
  "payload": {"customer": "cus_Nf3k", "amount_due": 4900, "message": "Card declined for invoice INV-1042"}
}
```

### 2. Send the same event again (duplicate `idempotency_key`)

Run the `POST` from example 1 again. It returns `200` (not `202`) with the stored result. Nothing is queued, reclassified or re-alerted:

```json
{
  "event_id": 1,
  "duplicate": true,
  "status": "processed",
  "status_url": "/events/1",
  "classifier": "mock",
  "alert_status": "logged",
  "triage": {"category": "payment", "priority": "high", "summary": "payment event 'invoice.payment_failed' from stripe: Card declined for invoice INV-1042", "suggested_action": "..."}
}
```

A duplicate that arrives while the first copy is still being triaged also gets `200`, with `status: "received"` or `"processing"` and `triage: null`.

### 3. Simulate an LLM outage (`classifier: "fallback"`)

Restart with live mode on and the LLM pointed at a port where nothing is listening. Environment variables override `.env`:

```bash
MOCK_MODE=false LLM_BASE_URL=http://127.0.0.1:9/v1 .venv/bin/uvicorn app.main:app
```

```bash
curl -s -X POST localhost:8000/webhook \
  -H "X-Webhook-Secret: $WEBHOOK_SECRET" -H 'Content-Type: application/json' \
  -d '{"idempotency_key": "dd-alert-77812", "source": "datadog", "event_type": "monitor.triggered",
       "payload": {"title": "api-gateway p99 latency > 2s, 503 errors rising", "env": "prod"}}'
```

`202` with `"event_id": 2`. Then `curl -s localhost:8000/events/2 -H "X-Webhook-Secret: $WEBHOOK_SECRET"` (trimmed):

```json
{
  "id": 2,
  "status": "processed",
  "attempts": 1,
  "classifier": "fallback",
  "alert_status": "skipped",
  "triage": {
    "category": "incident",
    "priority": "high",
    "summary": "incident event 'monitor.triggered' from datadog: api-gateway p99 latency > 2s, 503 errors rising",
    "suggested_action": "Check service logs and error tracking for the failing component; page on-call if it repeats."
  },
  "error": null
}
```

The server log records why:
`WARNING app.classifier: LLM classification failed (ConnectError: [Errno 111] Connection refused); using rule-based fallback`

### 4. Use a real LLM (`classifier: "llm"`)

Set these in `.env` (Gemini shown; OpenAI and Ollama are in `.env.example`) and restart:

```bash
MOCK_MODE=false
LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
LLM_API_KEY=your-key
LLM_MODEL=gemini-3.5-flash-lite
```

Model ids get retired. To see which ones your key can use, run:

```bash
curl -s -H "x-goog-api-key: $LLM_API_KEY" 'https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000' | grep '"name"'
```

Pick a fast model. A slow one can exceed `LLM_TIMEOUT_SECONDS`, and the event then goes to the rules.

Send example 3's event again with a new `idempotency_key`:

```bash
curl -s -X POST localhost:8000/webhook \
  -H "X-Webhook-Secret: $WEBHOOK_SECRET" -H 'Content-Type: application/json' \
  -d '{"idempotency_key": "dd-alert-77813", "source": "datadog", "event_type": "monitor.triggered",
       "payload": {"title": "api-gateway p99 latency > 2s, 503 errors rising", "env": "prod"}}'
```

`202` with `"event_id": 3`. The real result from `gemini-3.5-flash-lite`, via `GET /events/3` (trimmed), was ready 1.3 seconds later:

```json
{
  "id": 3,
  "status": "processed",
  "attempts": 1,
  "classifier": "llm",
  "alert_status": "skipped",
  "triage": {
    "category": "incident",
    "priority": "critical",
    "summary": "The API gateway in production is experiencing high p99 latency exceeding 2 seconds alongside rising 503 error rates.",
    "suggested_action": "Check the API gateway health, inspect recent deployments or infrastructure bottlenecks, and escalate to the networking team if necessary."
  },
  "error": null
}
```

Compare it with example 3. The rules said `high`, but the model weighed the production 503s and chose `critical`, and its summary and action are specific to this alert. If you see `"fallback"` instead, the server log gives the reason, such as a bad key, an unknown model name or a timeout.

### 5. Read the audit trail

```bash
curl -s 'localhost:8000/events?limit=20&offset=0' -H "X-Webhook-Secret: $WEBHOOK_SECRET"
```

Returns events newest first, with `total`, `limit` and `offset`. Each item has the same fields as `GET /events/{id}`: the original payload, status, attempts, triage, classifier, alert status, any error, and received/processed timestamps.

To let a dashboard or a demo read events without the webhook secret, set `EVENTS_READ_KEY` and send it as `X-Read-Key`. The read key can't post webhooks.

### 6. Kill it mid-triage

With Docker and a real LLM, send an event and hard-kill the container while the LLM call is in flight. Then start it again:

```bash
docker compose kill -s SIGKILL triage   # within a second of the POST
docker compose up -d
docker compose logs triage | grep -E "Requeued|processed"
```

Real log from that test. The event was `processing` when the container died:

```
WARNING app.worker: Requeued 1 event(s) interrupted by the last shutdown
INFO app.worker: Event 5 processed: deployment/high via llm, alert skipped
```

`GET /events/5` then shows `"status": "processed"` with `"attempts": 2`. The interrupted attempt is counted.

### 7. Receive a GitHub webhook

`POST /webhook/github` takes GitHub's own request format. It verifies the `X-Hub-Signature-256` signature (HMAC-SHA256 of the raw body), uses `X-GitHub-Delivery` as the `idempotency_key` and `X-GitHub-Event` as the `event_type`, and queues the event like any other. It also stores a SHA-256 hash of the authenticated raw body and deduplicates replays by that hash, so resending the same signed body with a different `X-GitHub-Delivery` header is still treated as a duplicate. Set `GITHUB_WEBHOOK_SECRET` in `.env` first; without it this endpoint returns `404`.

Sign and send a delivery the way GitHub does:

```bash
export GITHUB_WEBHOOK_SECRET=the-secret-from-your-env-file

cat > payload.json <<'EOF'
{"action": "completed",
 "workflow_run": {"name": "CI", "display_title": "Bump API client to v2.4", "head_branch": "main", "conclusion": "failure"},
 "repository": {"full_name": "acme/api"},
 "sender": {"login": "octocat"}}
EOF

SIG="sha256=$(openssl dgst -sha256 -hmac "$GITHUB_WEBHOOK_SECRET" payload.json | awk '{print $NF}')"

curl -s -X POST localhost:8000/webhook/github \
  -H "X-Hub-Signature-256: $SIG" -H 'X-GitHub-Event: workflow_run' \
  -H 'X-GitHub-Delivery: 5c1b7e2a-0d4f-4d6e-9a1f-3b8e2c7d9a10' \
  -H 'Content-Type: application/json' --data-binary @payload.json
```

The signature covers the exact bytes sent, so use `--data-binary` (plain `-d @file` strips newlines and the signature would no longer match). The response is `202`:

```json
{"event_id": 6, "duplicate": false, "status": "received", "status_url": "/events/6", "classifier": null, "alert_status": null, "triage": null}
```

Run the same `curl` again and you get `200` with `"duplicate": true`. Change one byte of the body, or send a wrong signature, and you get `401` with nothing stored.

`GET /events/6` shows the result (real output from `gemini-3.5-flash-lite`, trimmed):

```json
{
  "id": 6,
  "idempotency_key": "5c1b7e2a-0d4f-4d6e-9a1f-3b8e2c7d9a10",
  "source": "github:acme/api",
  "event_type": "workflow_run",
  "status": "processed",
  "classifier": "llm",
  "triage": {
    "category": "deployment",
    "priority": "high",
    "summary": "The CI workflow run for the main branch failed during the API client update.",
    "suggested_action": "Check the GitHub Actions logs to identify the cause of the CI failure and revert or fix the commit."
  },
  "payload": {
    "action": "completed",
    "workflow_run": {"name": "CI", "display_title": "Bump API client to v2.4", "head_branch": "main", "conclusion": "failure"},
    "sender": "octocat"
  }
}
```

**Connecting a real repository:** Settings > Webhooks > Add webhook. Set the payload URL to `https://your-host/webhook/github`, the content type to `application/json` (the form-encoded option gets `415`), and the secret to your `GITHUB_WEBHOOK_SECRET`, then pick the events you want. GitHub needs a public URL, so use a tunnel for local testing (for example `cloudflared tunnel --url http://localhost:8000`, which needs no account). The `ping` GitHub sends when you save gets `200` and isn't stored.

**Checked against real GitHub (2026-12-14):** a webhook on this repository, pointed through a cloudflared quick tunnel at the Docker container with a live Gemini classifier. GitHub's delivery log and the service's own records showed:

| Delivery | Response | Result |
|---|---|---|
| `ping` (sent when the webhook was saved) | `200` | Not stored |
| `push` (GitHub's "test" of the latest push) | `202` | Stored once with `X-GitHub-Delivery` as its key; triaged by `"llm"` as deployment / low |
| The same `push`, sent again with GitHub's **Redeliver** button | `200` | GitHub reused the original delivery id, so it was treated as a duplicate: still one row, `attempts: 1`, no second LLM call |
| A forged `X-Hub-Signature-256`, and a missing one, sent to the public URL | `401` | Not stored |

Only `push` and `ping` were tried live. Other event types are covered by the signed-request tests.

**What's stored:** the payload is a reduced copy of GitHub's. Real GitHub payloads are mostly API URL boilerplate (a repository object alone is several KB), which would push the useful parts out of the LLM prompt and mislead the keyword rules (`subscription_url` contains the payment keyword "subscription"). So URLs, node ids and emails are dropped, users and repositories are reduced to their names, and long lists and strings are cut. The repository name goes into `source`. The original body isn't kept.

### 8. Wrong secret

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8000/webhook \
  -H 'X-Webhook-Secret: wrong' -H 'Content-Type: application/json' -d '{"idempotency_key": "x"}'
# 401
```

## API

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /webhook` | `X-Webhook-Secret` | Store and queue one event: `202` when new, `200` for a duplicate |
| `POST /webhook/github` | `X-Hub-Signature-256` | GitHub's own webhook format. `202` when new, `200` for a duplicate or a `ping`, `401` for a bad signature, `404` if `GITHUB_WEBHOOK_SECRET` is unset |
| `GET /events/{id}` | `X-Webhook-Secret` or `X-Read-Key` | One event's status and triage (poll this after a `202`); `404` if unknown |
| `GET /events?limit=20&offset=0` | `X-Webhook-Secret` or `X-Read-Key` | Recent events, newest first (`limit` 1–100) |
| `GET /health` | none | `200 {"status": "ok"}` if SQLite is readable and the worker is running, otherwise `503` |

Request body for `POST /webhook`:

```json
{
  "idempotency_key": "required, unique per event (use the provider's event id)",
  "source": "optional, e.g. stripe",
  "event_type": "optional, e.g. invoice.payment_failed",
  "payload": { "any": "JSON object" }
}
```

Fields in the response and in `/events`:

- `classifier`: `mock`, `llm` or `fallback`
- `alert_status`:
  - `logged`: mock mode
  - `sent`
  - `skipped`: no alert URL is set
  - `failed`: the alert didn't send, but the event was still processed
- `status`: `received` (queued), `processing`, `processed` or `failed` (gave up after 3 attempts)
- `attempts`: how many times the worker has started on this event

## Configuration

All settings are environment variables. See `.env.example`.

| Variable | Default | Notes |
|---|---|---|
| `WEBHOOK_SECRET` | (none) | Required. The server will not start without it or with a known placeholder such as `change-me`. |
| `EVENTS_READ_KEY` | empty | Optional read-only key for `GET /events`. |
| `GITHUB_WEBHOOK_SECRET` | empty | The secret set on the GitHub webhook. Empty disables `POST /webhook/github`. |
| `MOCK_MODE` | `true` | `true`: rule-based triage, alerts only logged. `false`: LLM and real alerts. |
| `LLM_BASE_URL` | empty | Any OpenAI-compatible API, including Gemini, OpenAI and Ollama. Required when `MOCK_MODE=false`. |
| `LLM_API_KEY` | empty | Sent as `Authorization: Bearer ...` when set. |
| `LLM_MODEL` | empty | Required when `MOCK_MODE=false`. The server won't start without it. |
| `LLM_TIMEOUT_SECONDS` | `5` | Per LLM call. When it runs out, the rules take over. |
| `ALERT_WEBHOOK_URL` | empty | Slack or Discord incoming webhook. The format is detected from the URL. |
| `DATABASE_PATH` | `data/triage.db` | Fixed to `/app/data/triage.db` in Docker. |

## Design notes

- **Deduplication happens in the database, not in Python.** The event is inserted first with `ON CONFLICT DO NOTHING`. Two simultaneous deliveries of the same key can't both be processed.
- **SQLite is the queue.** No Redis or Celery. Events wait in the same table that holds the audit trail, so there's nothing extra to run or keep in sync, and a restart loses nothing.
- **A payload can't crash-loop the service.** Each start on an event counts as an attempt. After 3, the event is marked `failed` with the reason in `error`, and the worker moves on.
- **At most two LLM calls per attempt.** The second call happens only if the provider rejects `response_format` with a 400 or 422. Auth errors, rate limits, 5xx responses and timeouts go straight to the rules.
- **The LLM's output is validated.** Category and priority must be in a fixed list, or the rules are used instead. A model can't invent a priority your alerting doesn't understand.
- **A failed alert doesn't fail the event.** It's recorded as `alert_status: "failed"`, so you can find it in `/events`.
- **Secrets are compared in constant time.** The read key is separate from the write secret, and an unset read key never matches an empty header.

## Tests

```bash
.venv/bin/pytest
```

92 tests make no network calls. They run the real background worker and poll `GET /events/{id}` the way a client would. The LLM tests replace only the network layer of the HTTP client, so request building, error handling and parsing all run for real. They cover:

- the `202` then poll flow, duplicates (while queued and after processing), and wrong or missing secrets
- worker retries, giving up after 3 attempts, and a resend requeuing a failed event
- restart recovery of `received` and `processing` events, and upgrading a Phase 2 database in place
- LLM fallback on timeouts, HTTP errors and invalid output, and the `response_format` retry
- GitHub signatures (valid, wrong, missing, body changed after signing, non-ASCII header, secret unset), duplicate deliveries, `ping`, bad content types, and payload shrinking
- `/health` (including a stopped worker), and `/events` paging, lookup and auth

## Known limits

- **One event at a time.** A single worker thread processes events in order, about 40 a minute at Gemini's ~1.4s per call. That's fine for alert-level traffic. For more, run several worker threads, each claiming rows atomically.
- **Alerts are at-least-once.** If the process dies after the Slack/Discord alert is sent but before the result is saved, recovery triages the event again and alerts again. Exactly-once would need the alert itself recorded before sending.
- **Only GitHub has a native adapter.** Everything else uses the shared-secret header and the envelope above. A Stripe adapter would verify `Stripe-Signature` (including its timestamp check) and map the event id to `idempotency_key`.
- **The GitHub adapter has been run against real GitHub only for `push` and `ping` deliveries** ([details](#7-receive-a-github-webhook)). Other event types are tested with signed requests built to GitHub's documented format. It keeps a reduced copy of each payload, not the original body.
- **SQLite means a single instance.** The worker assumes it's the only one; at startup it requeues every `processing` row. Don't run uvicorn with `--workers` above 1: each process would start its own worker and requeue the others' in-flight events. Running more than one replica needs Postgres and per-worker leases.
- **Request bodies are capped at 1 MiB.** Larger POST bodies get `413` with `{"detail": "Request body too large"}` before parsing.

## Layout

```
app/
  main.py        routes, auth, worker start/stop
  worker.py      background triage worker (SQLite-backed queue)
  github.py      GitHub signature check and payload shrinking
  classifier.py  rule-based classifier, LLM client, fallback logic
  notifier.py    Slack / Discord alerts
  db.py          SQLite schema and queries
  schemas.py     Pydantic models
  config.py      settings from environment / .env
tests/           pytest suite (no network)
```

## License

[MIT](LICENSE)
