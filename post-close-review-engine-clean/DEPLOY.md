# Deployment runbook

Step-by-step guide for taking this service from "code in a repo" to "live in
production." Written for the engineer doing the actual deploy. Should take
~half a day end-to-end if all the prerequisites are in place.

If you're the engineer reading this for the first time, also read `README.md`
for architecture context before starting.

## Prerequisites (must be in place before you start)

These come from people outside the deploying engineer's control. Don't start
deployment until all of them are confirmed:

| # | what | who provides | where it goes |
|---|------|--------------|---------------|
| 1 | Snowflake service account credentials (user + password) | Data team (Bhavik) — request `REVIEW_ENGINE_SVC` user with `REVIEW_ENGINE_RW_ROLE` granted | Production secret as `SNOWFLAKE_USER` + `SNOWFLAKE_PASSWORD` |
| 2 | Snowflake source view + tables exist | Already done; verify with `SELECT COUNT(*) FROM DWH.REVIEW_ENGINE.transactions_closed` | n/a |
| 3 | Iterable track-scoped API key | Marketing (Nicolette) generates in Iterable UI → Integrations → API Keys → Server-Side → "Track" scope | Production secret as `ITERABLE_API_KEY` |
| 4 | Iterable journey + template are live | Nicolette has built journey listening for `post_close_review_eligible` event, with email template that uses the merge fields documented below | n/a |
| 5 | Webhook token (random secret) | You generate via `openssl rand -hex 32` | Production secret as `ITERABLE_WEBHOOK_TOKEN`; also given to Nicolette to enter into Iterable's webhook config |
| 6 | Admin API key (random secret) | You generate via `openssl rand -hex 32` | Production secret as `ADMIN_API_KEY`; used to guard `/admin/*` + `/dashboard` endpoints |
| 7 | Real Trustpilot review URL | Marketing or Trustpilot account owner | Already wired into `src/sentiment.py` — verify the URL resolves |
| 8 | Real BBB review URL | Marketing or whoever owns Opendoor's BBB listing | Already wired into `src/sentiment.py` (Tempe profile) — verify it's the right listing |
| 9 | Slack incoming webhook URL for `#cx-alerts` channel (optional) | Slack workspace admin or you | Production secret as `SLACK_CX_WEBHOOK_URL` |
| 10 | Slack incoming webhook URL for `#ops-alerts` channel (optional) | Same | Production secret as `SLACK_OPS_WEBHOOK_URL` |

Items 1-6 are required for v1 to function. Items 7-8 are required for the
rating click flow to land customers on the right pages. Items 9-10 are
optional and can be added later.

## Step 1: Verify review platform URLs (~5 minutes)

v1 routes positive responders 50/50 to Trustpilot and BBB. The repo ships
with real URLs for both — verify each resolves to a working review form
before going live. See `src/sentiment.py` → `review_url()`:

```python
base = {
    Platform.TRUSTPILOT: "https://www.trustpilot.com/evaluate/opendoor.com",
    Platform.BBB: ("https://www.bbb.org/us/az/tempe/profile/"
                   "real-estate-services/opendoor-1126-1000060421/leave-a-review"),
    Platform.CX_QUEUE: "https://opendoor.com/feedback/{send_id}",
}[platform]
```

How to verify each:

- **Trustpilot**: Sign into Trustpilot Business → the "Ask for reviews" URL
  is `https://www.trustpilot.com/evaluate/opendoor.com`. Confirm the form
  loads and accepts a submission.

- **BBB**: The URL points to Opendoor's Tempe BBB profile (real-estate
  services category). Confirm this is the canonical Opendoor profile (BBB
  has multiple listings if subsidiaries are registered separately) and
  that the `/leave-a-review` page loads.

- **CX queue**: Either an internal Opendoor feedback form
  (e.g. `https://opendoor.com/feedback/{send_id}`) or a generic "thanks for
  the feedback, we'll be in touch" landing page. If Opendoor doesn't have
  this page, marketing or CX needs to create one before launch.

If you change any URL, rebuild the container image.

## Step 2: Build + push the container image

GitHub Actions CI (configured in `.github/workflows/ci.yml`) automatically
builds and pushes to GHCR on every push to main. If CI is configured for
your environment, just merge to main and the image lands at:

```
ghcr.io/opendoor/review-engine:latest
ghcr.io/opendoor/review-engine:<sha>
```

If CI isn't set up, build manually:

```bash
docker build -t ghcr.io/opendoor/review-engine:latest .
docker push ghcr.io/opendoor/review-engine:latest
```

## Step 3: Apply Snowflake schema

If `DWH.REVIEW_ENGINE.transactions_closed` already returns rows when queried
under `REVIEW_ENGINE_RW_ROLE`, skip this step. Otherwise, in Snowsight under
the `REVIEW_ENGINE_RW_ROLE` role:

1. Paste contents of `sql/001_initial_schema.sql`, click "Run all"
2. Paste contents of `sql/002_source_view.sql`, click "Run all"

Verify:

```sql
SELECT COUNT(*) FROM DWH.REVIEW_ENGINE.transactions_closed;
```

Should return ~1,500-2,000 rows depending on time of year.

## Step 4: Create the Kubernetes secret

Edit `deployment/k8s/secret.template.yaml` (or use whatever secret-management
solution Opendoor uses — Vault, 1Password Connect, AWS Secrets Manager, etc.)
and fill in the actual values:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: review-engine-secrets
  namespace: marketing
type: Opaque
stringData:
  # Snowflake
  SNOWFLAKE_ACCOUNT: opendoor-prod        # confirm with data team
  SNOWFLAKE_USER: REVIEW_ENGINE_SVC
  SNOWFLAKE_PASSWORD: <from bhavik>
  SNOWFLAKE_WAREHOUSE: INTERACTIVE_WH
  SNOWFLAKE_DATABASE: DWH
  SNOWFLAKE_ROLE: REVIEW_ENGINE_RW_ROLE

  # Iterable
  ITERABLE_USE_EVENTS: "true"
  ITERABLE_API_KEY: <from nicolette>
  ITERABLE_WEBHOOK_TOKEN: <random hex string you generated>

  # Twilio (dormant in v1; placeholders are fine)
  TWILIO_ACCOUNT_SID: placeholder
  TWILIO_AUTH_TOKEN: placeholder

  # Admin
  ADMIN_API_KEY: <random hex string for /admin/* + /dashboard auth>

  # Slack (optional)
  SLACK_CX_WEBHOOK_URL: <opendoor cx-alerts incoming webhook URL>
  SLACK_OPS_WEBHOOK_URL: <opendoor ops-alerts incoming webhook URL>
```

Apply:

```bash
kubectl apply -f deployment/k8s/secret.template.yaml
```

## Step 5: Deploy the workloads

```bash
kubectl apply -f deployment/k8s/
```

This creates:

- `review-engine-scheduler` — single pod running the 4-hour cron + 6-hour
  attribution job + daily journey close-out + dashboard regen
- `review-engine-server` — 2 pods running the FastAPI server (rating
  callback, webhook handler, dashboard endpoint, admin endpoints)
- `review-engine-service` — internal cluster IP for the server pods
- `review-engine-hpa` — horizontal pod autoscaler

Verify the pods come up healthy:

```bash
kubectl get pods -n marketing | grep review-engine
kubectl logs -n marketing -l app=review-engine-server --tail=50
```

Look for "Uvicorn running on http://0.0.0.0:8080" in the logs.

## Step 6: DNS / Ingress routing

The rating buttons in customer emails point to
`https://opendoor.com/r/{send_id}?r={1-10}`. For those to work, Opendoor's
ingress (whatever handles `opendoor.com` traffic) needs a rule routing
`/r/*` to the `review-engine-service`.

The exact mechanism depends on Opendoor's setup (Cloudflare worker, nginx
ingress, ALB, etc.). The principle:

```
Pattern: opendoor.com/r/*
   →
Service: review-engine-service.marketing.svc.cluster.local:8080
```

The same routing should expose:

- `/webhooks/iterable` → so Iterable can POST delivery/open/bounce events
- `/dashboard` → so operators can view the live dashboard
- `/admin/*` → so admins can trigger manual regen / pause / etc.
- `/healthz`, `/readyz`, `/metrics` → for monitoring (usually exposed only
  internally, not at opendoor.com)

If standing up new public DNS isn't possible, an alternative is to put the
service behind a different subdomain like `reviews.opendoor.com` — but then
the email URLs in the iterable payload (`rating_url_*`) need to be updated
to match. Edit `SENTIMENT_BASE_URL` in `src/integrations/iterable_events.py`
if you go this route.

## Step 7: Configure Iterable system webhooks

Marketing (Nicolette) does this from the Iterable UI. Send her the URL +
token + events to subscribe to:

```
URL: https://opendoor.com/webhooks/iterable?token=<ITERABLE_WEBHOOK_TOKEN value>
Events to subscribe:
  - emailDelivered
  - emailOpen
  - emailBounce
  - emailUnSubscribe
  - emailComplaint
```

After she saves the config, Iterable will start POSTing events to that URL
whenever something happens with the emails. Our backend validates the token,
parses the event, and writes the state to Snowflake.

This step is optional for v1 — without webhooks, the basic email send +
rating click flow still works. You only lose the delivery/open analytics
on the dashboard.

## Step 8: Smoke test

### 8a. Pipeline + Iterable event firing

Trigger a manual pipeline pass and confirm one event lands in Iterable:

```bash
curl -X POST https://opendoor.com/admin/run-once \
  -H "Authorization: Bearer <ADMIN_API_KEY>"
```

Check the response for `"sent_email": N` where N > 0. Then verify in
Iterable that the events landed (under the recipient's user profile).

### 8b. Rating click flow

Pick yourself or someone willing to be a test recipient. They click a rating
button in their test email. Confirm:

- Click lands on `opendoor.com/r/{send_id}?r={N}` (no 404)
- Server processes it (look at logs)
- Browser redirects to the appropriate platform URL
- Snowflake `sentiment_responses` table has a new row

### 8c. Dashboard

Open `https://opendoor.com/dashboard?token=<ADMIN_API_KEY>` in a browser.
Confirm the dashboard renders with real numbers. If the cron hasn't
populated it yet, hit:

```bash
curl -X POST https://opendoor.com/admin/regen-dashboard \
  -H "Authorization: Bearer <ADMIN_API_KEY>"
```

Then refresh the dashboard.

## Step 9: Soft launch

After the smoke test passes:

1. **Limit daily volume.** Edit a feature flag or env var to cap sends at
   10 per day for the first 3 days. (Currently there's no built-in cap;
   the simplest way is to set `REVIEW_ENGINE_ENABLED=false` and manually
   run `/admin/run-once` once a day.)
2. **Monitor the dashboard daily.** Watch:
   - Delivery rate (should be >95%)
   - Bounce rate (should be <2%)
   - Sentiment split (should skew positive — roughly 60-80% rating ≥8)
   - Any DLQ entries (should be 0 or very few)
3. **Ramp to full volume** after 3 days if metrics look clean.

## Step 10: Sharing the dashboard

Once the dashboard is live at `opendoor.com/dashboard?token=...`, share the
URL with whoever needs it (the URL contains the admin token, so treat it
like a password):

- Marketing team for daily/weekly review
- CX team lead for negative-rating awareness
- Engineering for ops/debugging

For tighter access control (per-person tokens, SSO, etc.), see the
"Dashboard access" section in the README. The shared-token approach is
fine for v1; upgrade to SSO when access starts to feel sloppy.

## Day-2 operations

| situation | what to do |
|-----------|-----------|
| Service unhealthy | `kubectl rollout restart deployment/review-engine-server -n marketing` |
| Need to halt sends temporarily | Set `REVIEW_ENGINE_ENABLED=false` in the secret, then `kubectl rollout restart deployment/review-engine-scheduler -n marketing` |
| Iterable API key rotated | Update `ITERABLE_API_KEY` in the secret, restart both deployments |
| Snowflake password rotated | Same flow with `SNOWFLAKE_PASSWORD` |
| Source view schema changed (data team altered upstream tables) | Update `sql/002_source_view.sql`, re-run in Snowsight |
| Need to add new fields to the iterable event payload | Edit `src/integrations/iterable_events.py`, add to `data_fields` dict, redeploy |
| Adding new review platform | Add to `Platform` enum in `src/models.py` + `review_url()` in `src/sentiment.py` + the weights dict |

## Common issues

| symptom | likely cause |
|---------|--------------|
| Pods crashloop with `KeyError: 'ITERABLE_API_KEY'` | Secret not applied; check `kubectl get secret review-engine-secrets -n marketing` |
| Pods crashloop with snowflake auth error | `SNOWFLAKE_USER` or `SNOWFLAKE_PASSWORD` wrong; check with data team |
| `/r/{send_id}` returns 404 | DNS/ingress not routing to the service; see Step 6 |
| Iterable webhook POSTs returning 401 | Token mismatch between Iterable's config and `ITERABLE_WEBHOOK_TOKEN` in the secret |
| Customer clicks rating, gets sent to wrong platform | Check `src/sentiment.py` review_url() — placeholder URLs may not have been replaced |
| Dashboard shows empty | Cron hasn't run yet; hit `/admin/regen-dashboard` once to force a fresh render |

## Contacts

| domain | who |
|--------|-----|
| Snowflake schema / data team | Bhavik Vadhia <bhavik.vadhia@opendoor.com> |
| Iterable journey / templates | Nicolette (marketing) |
| Engineering / deploy questions | David Thornton <david.thornton@opendoor.com> (iterable eng resource) |
| Project owner | Garbo Hu <garbo.hu@opendoor.com> |
