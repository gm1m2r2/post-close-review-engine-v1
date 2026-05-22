# Opendoor Post-Close Review Engine

Production Python service that turns closed Opendoor transactions into
post-close review prompts on a 1–10 scale. Sentiment-aware routing sends
positive ratings (8–10 by default) 50/50 to Trustpilot and BBB, and
negative ratings (1–7) to CX. Posted reviews are attributed back to the
send that drove them. To change the cutoff (e.g. NPS-style 9–10 only),
edit `POSITIVE_THRESHOLD` in `src/sentiment.py`.

```
┌─────────────────┐       ┌─────────────────────┐       ┌────────────────┐
│   Snowflake     │ ────▶ │  Pipeline (4 hrs)   │ ────▶ │   Iterable     │
│  - closes       │       │  - eligibility scan │       │  - journey     │
│  - journey      │       │  - emit track event │       │  - template    │
│  - sends        │       │                     │       │  - send        │
│  - sentiment    │       │  - webhook handlers │       └────────┬───────┘
│  - reviews      │ ◀──── │                     │ ◀──── delivered/opened/
└─────────────────┘       └──────────┬──────────┘       bounced/unsub
                                     │
                                     ▼
                          ┌─────────────────────┐
                          │ Sentiment routing   │
                          │  ≥8 → Trustpilot/BBB│
                          │  ≤7 → CX queue+Slack│
                          └──────────┬──────────┘
                                     │
                                     ▼
                          ┌─────────────────────┐       ┌────────────────┐
                          │ Attribution (6h)    │ ◀──── │ Trustpilot +   │
                          │ probabilistic match │       │ BBB pollers    │
                          └─────────────────────┘       └────────────────┘
```

The pipeline runs every 4 hours (matched to the upstream
`DWH.ACQUISITION.ACQ_L2_FLIP_DETAILS` airflow refresh). On each pass it scans the Snowflake
source view for closes that don't yet have a `post_close_review_eligible`
event fired, and emits the event to Iterable. The Iterable journey owns
the wait-before-send (currently 5 days), the email template, and the
actual delivery. This service does NOT render email bodies; the only
content we ship per recipient is identity + market + close metadata +
five unique rating-button URLs that link back to our backend.

> **Deploying for the first time?** Read `DEPLOY.md` for the step-by-step
> runbook (secrets, DNS, real review URLs, webhook config, smoke test).
> The README below covers architecture; `DEPLOY.md` covers go-live.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env       # fill in real values
PYTHONPATH=. pytest -q     # 17 tests
```

To run the service against real Snowflake + Iterable, populate `.env`
with credentials for the apps in the table below, then either run with
docker compose for local dev:

```bash
docker compose up
```

…or apply the Kubernetes manifests for production:

```bash
kubectl apply -f deployment/k8s/
```

## Configuration

All config flows through environment variables (12-factor). The full set
lives in `.env.example`. The non-obvious ones:

| Variable | Purpose | Notes |
|---|---|---|
| `ITERABLE_USE_EVENTS` | Toggle event-driven vs legacy direct-send | `true` (default, recommended). `false` falls back to `/api/email/target`. |
| `REVIEW_ENGINE_ENABLED` | Kill switch | Set `false` to halt all sends without taking the service down. |

Track API key (for Iterable) and write access to Snowflake are the two
hard requirements. Twilio and Trustpilot are only needed for the
corresponding downstream features (SMS follow-up, Trustpilot
attribution). BBB attribution doesn't need creds — the poller scrapes
the public profile.

## Apps and services required

| # | App | Used for | How to provision |
|---|---|---|---|
| 1 | Snowflake | Source-of-truth DB | Run `sql/000_snowflake_grants.sql` as SECURITYADMIN + SYSADMIN |
| 2 | Iterable | Email template, journey, send, suppression | Track-scope API key; journey listens for `post_close_review_eligible`; marketing owns template + copy |
| 3 | Twilio | SMS follow-up (v1.1, optional) | Messaging Service SID |
| 4 | Trustpilot Business | Pull Trustpilot reviews for attribution | API key + secret |
| 5 | BBB | Pull BBB reviews for attribution | No credentials — scraper polls the public Opendoor profile |
| 6 | Slack | CX alerts on negative ratings, ops alerts on DLQ | 2 incoming webhooks |
| 7 | Kubernetes | Where the service runs | Manifests in `deployment/k8s/` |
| 8 | DNS / Ingress | Route `opendoor.com/r`, `/webhooks` to the service | Platform team |

Items 1–2 and 7–8 are required for v1. Items 3–6 are progressive
enhancements that can be added without rearchitecting.

## Snowflake setup (one-time)

The service uses a dedicated role and database, with read grants on four
DWH tables. The data team runs `sql/000_snowflake_grants.sql` once
(needs SECURITYADMIN + SYSADMIN). After that, the service can deploy
`sql/001_initial_schema.sql` (engine's own tables) and
`sql/002_source_view.sql` (the view the pipeline reads) under its own
role.

Source tables:

- `DWH.ACQUISITION.ACQ_L2_FLIP_DETAILS` — close date, market, sale price
- `DWH.DW.AX_LEADS` — fresh source of email + phone (updates daily)
- `DWH.DATA_MART_SELLER.LWOD_CONTRACTS` — list-with-Opendoor flag
- `DWH.CUSTOMER.SUBSCRIPTIONS` — email opt-out state

The view (`DWH.REVIEW_ENGINE.transactions_closed`) maps those into the shape
the pipeline expects. Known limitation: `AX_LEADS.first_name` is empty
in current data, so first names are parsed from the email local part as
a heuristic. Customers whose email doesn't parse cleanly are filtered
out rather than sent low-quality personalization.

## Project layout

```
src/
├── pipeline.py          4-hr cron: scan Snowflake, fire track events
├── sentiment.py         Rating routing (50/50 Trustpilot/BBB on positives)
├── attribution.py       6-hour cron: match posted reviews back to sends
├── journey.py           Customer lifecycle state machine
├── dashboard.py         Operator dashboard HTML generator
├── scheduler.py         APScheduler bootstrap
├── server.py            FastAPI HTTP: rating callback + webhooks + admin
├── main.py              CLI entrypoint (server / scheduler / run-once)
├── config.py            Typed settings (pydantic-settings)
├── observability.py     structlog + Prometheus metrics
├── models.py            Domain dataclasses
├── storage.py           Storage protocol + InMemoryStorage for tests
├── alerts.py            Slack alerting
├── callback.py          Sentiment-tap URL handlers
├── sender.py            SenderClient protocol + Twilio glue
└── integrations/
    ├── iterable_events.py     Active iterable client (track-event)
    ├── iterable.py            Legacy direct-send (behind feature flag)
    ├── twilio_sms.py          Twilio + TCPA quiet hours + STOP/HELP
    ├── snowflake_db.py        Snowflake storage implementation
    └── trustpilot.py          Trustpilot Business API polling

tests/                   17 tests, all passing
sql/                     Snowflake grants + schema + source view
deployment/k8s/          Production manifests (scheduler + server + service + HPA)
config/                  Runtime settings.yaml
```

## How event-driven Iterable works

On COE day, the pipeline emits one event per eligible close. Body copy
is owned by the iterable template; we only ship identity + market +
close metadata + the 10 rating URLs:

```json
{
  "eventName": "post_close_review_eligible",
  "email": "customer@example.com",
  "dataFields": {
    "send_id": "snd_x9k2pq4mNv8R",
    "send_group_id": "sg_8eA3pPxL7m",
    "transaction_id": "5RMS9RQ5EBZEM",
    "customer_first_name": "Victor",
    "market": "Phoenix",
    "close_date": "2026-05-15",
    "transaction_type": "cash_offer",
    "rating_url_1":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=1",
    "rating_url_2":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=2",
    "rating_url_3":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=3",
    "rating_url_4":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=4",
    "rating_url_5":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=5",
    "rating_url_6":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=6",
    "rating_url_7":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=7",
    "rating_url_8":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=8",
    "rating_url_9":  "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=9",
    "rating_url_10": "https://opendoor.com/r/snd_x9k2pq4mNv8R?r=10"
  },
  "id": "snd_x9k2pq4mNv8R"
}
```

Marketing builds the journey (entry, wait step, send, optional reminder)
in the Iterable UI. The email template references the merge fields above:
`{{customer_first_name}}`, `{{market}}`, etc. The 10 rating buttons each
href to one `{{rating_url_N}}`. Clicks land on our backend
(`/r/{send_id}?r={n}`), which writes the rating to Snowflake and routes
(≥8 to a public review platform, ≤7 to CX). Iterable's standard webhooks
fire back to us for delivered / opened / bounced / unsubscribed events,
with `send_id` echoing through `dataFields` to correlate.

`id` on the event provides idempotency, so a retried pipeline pass
can't double-fire for the same send.

## Operations

Service exposes:

- `GET /health` — liveness probe
- `GET /metrics` — Prometheus scrape endpoint
- `GET /r/{send_id}?r={1-10}` — rating callback (public, takes the email click)
- `POST /webhooks/iterable?token=...` — Iterable system webhooks
- `POST /webhooks/twilio` — Twilio inbound SMS (STOP/HELP)
- `POST /admin/...` — guarded endpoints for journey replays + manual sends

The scheduler runs four jobs:

- pipeline pass — every 4 hrs (matched to upstream DWH refresh)
- attribution pass — every 6 hours
- journey close-out — daily at 03:00 UTC
- dashboard regen — every 4 hrs (same cadence as pipeline)

Halt sends without taking the service down by setting
`REVIEW_ENGINE_ENABLED=false`. The pipeline logs a warning each pass
but does nothing else.

## Cost back-of-envelope

At 500 closed transactions per week:

| Line item | Estimate |
|---|---|
| Iterable | Rounding error on existing account |
| Twilio SMS | ~$160 / year (when SMS lights up in v1.1) |
| Snowflake compute | A few credits / day |
| K8s pods (2 server + 1 scheduler, small) | ~$50 / month if separately costed |

Total run-rate well under $1k / year for the email-only v1.

## Known limitations

- `AX_LEADS.first_name` is empty in current data. First name is parsed
  from the email local part for the iterable template's
  `{{customer_first_name}}` merge field. Addresses that don't parse
  cleanly are filtered out by the source view. Production fix: data team
  populates `first_name` from the seller-inputs source.
- BBB attribution is best-effort. There's no public reviews API for BBB
  business profiles; the poller scrapes the public `/customer-reviews`
  page. Trustpilot has a real API and is the more reliable side of the
  attribution pipeline.

## Tests

```bash
PYTHONPATH=. pytest -q
```

17 tests covering: pipeline orchestration, sentiment routing, Iterable
event emission, webhook token verification.
