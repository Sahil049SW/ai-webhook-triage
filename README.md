# ai-webhook-triage

A small FastAPI service that receives webhooks from tools like Stripe, GitHub or Datadog and processes each event exactly once. It has an LLM label each event with a category, priority, summary and next action, records everything in SQLite and posts an alert to Slack or Discord.

If the LLM is slow, down or returns something unusable, the event is still triaged by deterministic rules. The response tells you which path was used.

**Input format.** `POST /webhook` takes one JSON envelope, `{idempotency_key, source, event_type, payload}`, and needs an `X-Webhook-Secret` header. Stripe and GitHub can't send either, so put a small relay in front of this service: your own forwarding code or an automation step (n8n, Zapier, Make). The relay puts the provider's event id in `idempotency_key` and its body in `payload`. Native Stripe and GitHub adapters are listed under [Known limits](#known-limits).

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
| Failed processing | The event is marked `failed` and the endpoint returns `500`. The provider's retry with the same key reprocesses it instead of being treated as a duplicate. |

## How it works

```mermaid
flowchart TD
    P["Webhook provider<br/>(Stripe, GitHub, Datadog, ...)"] -->|"POST /webhook<br/>X-Webhook-Secret"| S{"Secret valid?"}
    S -->|no| E401["401"]
    S -->|yes| I{"idempotency_key<br/>already stored?"}
    I -->|"yes"| DUP["200 duplicate: true<br/>stored triage returned"]
    I -->|"new, or earlier attempt failed"| RAW[("SQLite<br/>raw event, status=received")]
    RAW --> MODE{"MOCK_MODE"}
    MODE -->|true| RULES["Rule-based classifier<br/>classifier: mock"]
    MODE -->|false| LLM["LLM via OpenAI-compatible API<br/>classifier: llm"]
    LLM -->|"timeout, HTTP error,<br/>invalid JSON"| FB["Rule-based classifier<br/>classifier: fallback"]
    RULES --> ALERT["Slack / Discord alert<br/>(only logged in mock mode)"]
    LLM --> ALERT
    FB --> ALERT
    ALERT --> DONE[("SQLite<br/>triage, alert_status, status=processed")]
    DONE --> OK["200 duplicate: false"]
```

## Quickstart

The default `.env` runs in mock mode, with no API key and no network calls.

**Local (Python 3.12)**

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
.venv/bin/uvicorn app.main:app --reload
```

**Docker**

```bash
cp .env.example .env
docker compose up --build
```

Both serve on `http://localhost:8000`. In Docker, the database lives in the `triage-data` volume and survives restarts. Change `WEBHOOK_SECRET` in `.env` before exposing the service anywhere.

## Try it

The examples use the default secret, `change-me`. The responses shown are real output from this service.

### 1. Triage an event (`classifier: "mock"`)

```bash
curl -s -X POST localhost:8000/webhook \
  -H 'X-Webhook-Secret: change-me' -H 'Content-Type: application/json' \
  -d '{"idempotency_key": "evt_1QxStripe001", "source": "stripe", "event_type": "invoice.payment_failed",
       "payload": {"customer": "cus_Nf3k", "amount_due": 4900, "message": "Card declined for invoice INV-1042"}}'
```

```json
{
  "event_id": 1,
  "duplicate": false,
  "status": "processed",
  "classifier": "mock",
  "alert_status": "logged",
  "triage": {
    "category": "payment",
    "priority": "high",
    "summary": "payment event 'invoice.payment_failed' from stripe: Card declined for invoice INV-1042",
    "suggested_action": "Check the payment record in the billing dashboard and contact the customer if it failed."
  }
}
```

### 2. Send the same event again (duplicate `idempotency_key`)

Run the same command again. It returns `200` with the stored result. Nothing is reclassified and no second alert is sent:

```json
{
  "event_id": 1,
  "duplicate": true,
  "status": "processed",
  "classifier": "mock",
  "alert_status": "logged",
  "triage": { "category": "payment", "priority": "high", "...": "..." }
}
```

### 3. Simulate an LLM outage (`classifier: "fallback"`)

Restart with live mode on and the LLM pointed at a port where nothing is listening. Environment variables override `.env`:

```bash
MOCK_MODE=false LLM_BASE_URL=http://127.0.0.1:9/v1 .venv/bin/uvicorn app.main:app
```

```bash
curl -s -X POST localhost:8000/webhook \
  -H 'X-Webhook-Secret: change-me' -H 'Content-Type: application/json' \
  -d '{"idempotency_key": "dd-alert-77812", "source": "datadog", "event_type": "monitor.triggered",
       "payload": {"title": "api-gateway p99 latency > 2s, 503 errors rising", "env": "prod"}}'
```

```json
{
  "event_id": 2,
  "duplicate": false,
  "status": "processed",
  "classifier": "fallback",
  "alert_status": "skipped",
  "triage": {
    "category": "incident",
    "priority": "high",
    "summary": "incident event 'monitor.triggered' from datadog: api-gateway p99 latency > 2s, 503 errors rising",
    "suggested_action": "Check service logs and error tracking for the failing component; page on-call if it repeats."
  }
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
  -H 'X-Webhook-Secret: change-me' -H 'Content-Type: application/json' \
  -d '{"idempotency_key": "dd-alert-77813", "source": "datadog", "event_type": "monitor.triggered",
       "payload": {"title": "api-gateway p99 latency > 2s, 503 errors rising", "env": "prod"}}'
```

Real response from `gemini-3.5-flash-lite`, returned in 1.4 seconds:

```json
{
  "event_id": 3,
  "duplicate": false,
  "status": "processed",
  "classifier": "llm",
  "alert_status": "skipped",
  "triage": {
    "category": "incident",
    "priority": "critical",
    "summary": "The API gateway in production is experiencing high p99 latency exceeding 2 seconds alongside rising 503 errors.",
    "suggested_action": "Investigate API gateway health, check downstream service dependencies, and review recent deployments for regressions."
  }
}
```

Compare it with example 3. The rules said `high`, but the model weighed the production 503s and chose `critical`, and its summary and action are specific to this alert. If you see `"fallback"` instead, the server log gives the reason, such as a bad key, an unknown model name or a timeout.

### 5. Read the audit trail

```bash
curl -s 'localhost:8000/events?limit=20&offset=0' -H 'X-Webhook-Secret: change-me'
```

Returns events newest first, with `total`, `limit` and `offset`. Each item includes the original payload, triage, classifier, alert status, any error, and received/processed timestamps.

To let a dashboard or a demo read events without the webhook secret, set `EVENTS_READ_KEY` and send it as `X-Read-Key`. The read key can't post webhooks.

### 6. Wrong secret

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8000/webhook \
  -H 'X-Webhook-Secret: wrong' -H 'Content-Type: application/json' -d '{"idempotency_key": "x"}'
# 401
```

## API

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /webhook` | `X-Webhook-Secret` | Receive, deduplicate, triage, alert and record one event |
| `GET /events?limit=20&offset=0` | `X-Webhook-Secret` or `X-Read-Key` | Recent events, newest first (`limit` 1–100) |
| `GET /health` | none | `200 {"status": "ok"}` if SQLite is readable, otherwise `503` |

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
- `status`: `received`, `processed` or `failed`

## Configuration

All settings are environment variables. See `.env.example`.

| Variable | Default | Notes |
|---|---|---|
| `WEBHOOK_SECRET` | (none) | Required. The server will not start without it. |
| `EVENTS_READ_KEY` | empty | Optional read-only key for `GET /events`. |
| `MOCK_MODE` | `true` | `true`: rule-based triage, alerts only logged. `false`: LLM and real alerts. |
| `LLM_BASE_URL` | empty | Any OpenAI-compatible API, including Gemini, OpenAI and Ollama. Required when `MOCK_MODE=false`. |
| `LLM_API_KEY` | empty | Sent as `Authorization: Bearer ...` when set. |
| `LLM_MODEL` | empty | Required when `MOCK_MODE=false`. The server won't start without it. |
| `LLM_TIMEOUT_SECONDS` | `5` | Per LLM call. When it runs out, the rules take over. |
| `ALERT_WEBHOOK_URL` | empty | Slack or Discord incoming webhook. The format is detected from the URL. |
| `DATABASE_PATH` | `data/triage.db` | Fixed to `/app/data/triage.db` in Docker. |

## Design notes

- **Deduplication happens in the database, not in Python.** The event is inserted first with `ON CONFLICT DO NOTHING`. Two simultaneous deliveries of the same key can't both be processed.
- **At most two LLM calls per event.** The second call happens only if the provider rejects `response_format` with a 400 or 422. Auth errors, rate limits, 5xx responses and timeouts go straight to the rules, which keeps the response time bounded.
- **The LLM's output is validated.** Category and priority must be in a fixed list, or the rules are used instead. A model can't invent a priority your alerting doesn't understand.
- **A failed alert doesn't fail the event.** It's recorded as `alert_status: "failed"`, so you can find it in `/events`.
- **Secrets are compared in constant time.** The read key is separate from the write secret, and an unset read key never matches an empty header.

## Tests

```bash
.venv/bin/pytest
```

33 tests make no network calls. The LLM tests replace only the network layer of the HTTP client, so request building, error handling and parsing all run for real. They cover:

- valid triage, duplicate keys, reprocessing after a failure, and wrong or missing secrets
- LLM fallback on timeouts, HTTP errors and invalid output
- the `response_format` retry
- `/health`, and `/events` paging and auth

## Known limits

- **Triage runs inside the request.** The sender waits for the LLM call (up to `LLM_TIMEOUT_SECONDS`, or twice that if the `response_format` retry runs) plus the alert POST (up to 5 seconds). GitHub gives up after 10 seconds, so keep the timeout low. The next step for higher volume is to return `202` immediately and triage in a background worker.
- **There are no native provider adapters yet.** Authentication is a shared-secret header, and input must use the envelope above. A Stripe or GitHub adapter would verify `Stripe-Signature` or `X-Hub-Signature-256` and map the provider's event or delivery id to `idempotency_key`.
- **An interrupted event stays stuck.** If the process dies mid-triage, for example a deploy during the LLM call, the row stays `received`. Retries then get `duplicate: true` with no triage. Rows reclaimed automatically are only those marked `failed`. Find stuck rows with `/events`.
- **SQLite means a single instance.** Swap in Postgres to run more than one replica.
- **There's no request size limit.** Put a reverse proxy in front with a body size limit before exposing it publicly.

## Layout

```
app/
  main.py        routes, auth, request flow
  classifier.py  rule-based classifier, LLM client, fallback logic
  notifier.py    Slack / Discord alerts
  db.py          SQLite schema and queries
  schemas.py     Pydantic models
  config.py      settings from environment / .env
tests/           pytest suite (no network)
```
