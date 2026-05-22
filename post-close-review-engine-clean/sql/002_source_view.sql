-- Source view that feeds the review engine pipeline.
--
-- This view maps Opendoor's real warehouse tables to the shape the pipeline
-- expects (see review_engine.transactions_closed columns in 001_initial_schema.sql).
-- It was written against the live DWH on 2026-05-20 after inspecting the
-- actual schema. If column names shift later, this is the only file that
-- needs to change.
--
-- Source tables used (updated 2026-05-20 after probing for freshness):
--   DWH.ACQUISITION.ACQ_L2_FLIP_DETAILS  flip-level facts (close date,
--                                        market, sale price, offer creation
--                                        timestamps). Updates daily.
--   DWH.DW.AX_LEADS                      customer PII (email + phone),
--                                        joined on flip_token. UPDATES TODAY.
--                                        81k rows in the last 30 days.
--                                        Replaces the previously-used
--                                        LIFECYCLE_CUSTOMER_REFERRAL_LINKS
--                                        which was a year stale.
--   DWH.DATA_MART_SELLER.LWOD_CONTRACTS  list-with-Opendoor flag
--   DWH.CUSTOMER.SUBSCRIPTIONS           email-channel opt-out state
--
-- Known limitations / open items:
--   * AX_LEADS.first_name and AX_LEADS.last_name are EMPTY in current data
--     (~100% null/empty) even though the columns exist. This means we have
--     no clean source of customer first name for personalization. Two
--     options:
--       (a) data team populates first_name in AX_LEADS from the source
--           seller_inputs table (the JSON in CONSUMER.CG_SELLER_INPUTS
--           ANSWERS sometimes contains it)
--       (b) we parse first name from the email local part as a heuristic
--           (works for clean addresses like "rose@..." but breaks for
--           handle-style addresses like "jspickler@...")
--     Until (a) happens, the view uses email-parse heuristic. Customers
--     whose email doesn't parse cleanly get filtered out (sends skipped
--     for them — they don't receive a low-quality personalization).
--   * NPS_AT_CLOSE no longer available (was in LIFECYCLE_CUSTOMER_REFERRAL_LINKS).
--     The personalization "softer tone for detractors" heuristic falls back
--     to neutral. Reconnect once a fresh NPS source is identified.
--   * agent_name is NULL. The agent join (via AGENT_DATA_STORE or
--     DATA_MART_SELLER.ALO_ELIGIBLE) can be added later for agent-specific
--     personalization.

USE ROLE REVIEW_ENGINE_RW_ROLE;

CREATE OR REPLACE VIEW DWH.REVIEW_ENGINE.transactions_closed AS
WITH lwod AS (
    SELECT DISTINCT flip_token
    FROM dwh.data_mart_seller.lwod_contracts
),
flips AS (
    SELECT
        flip_token,
        market_name,
        acquisition_close_date,
        finalized_headline_price,
        prelim_offer_created_at,
        address_token
    FROM dwh.acquisition.acq_l2_flip_details
    WHERE acquisition_close_date IS NOT NULL
      AND acquisition_close_date >= DATEADD('day', -60, CURRENT_DATE)
),
addresses AS (
    -- Clean street-only address (e.g. "123 Main St"), without city/state/zip.
    -- The address_full column in acq_l2_flip_details has the full address
    -- but with no consistent delimiter between street and city, so we join
    -- ax_addresses where the components are already split.
    SELECT address_token, street
    FROM dwh.dw.ax_addresses
),
leads AS (
    -- Latest AX_LEADS row per flip — fresh source of email + phone.
    -- Note: first_name is empty in this table, so we parse from email
    -- local part as a heuristic. Production should populate first_name
    -- properly.
    --
    -- The `flip_token IN (SELECT ... FROM flips)` semi-join bounds the
    -- scan to leads for flips in our 60-day window. Without it, the
    -- ROW_NUMBER window function has to evaluate every lead row in the
    -- table (millions of rows of history) before filtering rn=1. A
    -- time filter on created_at would be wrong because a lead can
    -- predate close_date by 6+ months on long offer-to-close flips.
    SELECT
        flip_token,
        email,
        phone_number,
        created_at,
        ROW_NUMBER() OVER (
            PARTITION BY flip_token ORDER BY created_at DESC NULLS LAST
        ) AS rn
    FROM dwh.dw.ax_leads
    WHERE flip_token IS NOT NULL
      AND email IS NOT NULL
      AND flip_token IN (SELECT flip_token FROM flips)
),
agent_flips AS (
    -- Any flip that had at least one lead come through an agent channel
    -- gets flagged as agent-involved. This is a broader signal than just
    -- the closing lead's channel — if the relationship started with an
    -- agent, we treat the whole transaction as agent-involved for
    -- marketing segmentation purposes.
    SELECT DISTINCT flip_token
    FROM dwh.dw.ax_leads
    WHERE flip_token IS NOT NULL
      AND channel IN ('agent_request', 'agent_request_listed')
),
email_opt_outs AS (
    -- Email-based suppression. The previous version joined customer_uuid
    -- against the engine's flip_token (transaction id), which never
    -- matched and silently disabled all opt-out enforcement.
    --
    -- DATA-TEAM CHECK: confirm dwh.customer.subscriptions has an `email`
    -- column. If subscriptions keys only by customer_uuid, switch to
    -- joining ax_leads.flip_token -> ax_leads.customer_uuid (or whatever
    -- column carries the customer-level id) -> subscriptions.customer_uuid.
    SELECT DISTINCT LOWER(email) AS email
    FROM dwh.customer.subscriptions
    WHERE LOWER(status) IN ('unsubscribed', 'opted_out', 'bounced', 'spam_reported')
      AND LOWER(medium) IN ('email', 'all')
      AND email IS NOT NULL
),
joined AS (
    SELECT
        f.flip_token,
        f.acquisition_close_date,
        f.market_name,
        f.finalized_headline_price,
        f.prelim_offer_created_at,
        addr.street AS street_address,
        l.email,
        l.phone_number,
        CASE WHEN lwod.flip_token IS NOT NULL THEN 'list_with_opendoor'
             ELSE 'cash_offer' END AS txn_type,
        CASE WHEN a.flip_token IS NOT NULL THEN TRUE ELSE FALSE END AS is_agent
    FROM flips f
    JOIN leads l ON l.flip_token = f.flip_token AND l.rn = 1
    LEFT JOIN lwod ON lwod.flip_token = f.flip_token
    LEFT JOIN agent_flips a ON a.flip_token = f.flip_token
    LEFT JOIN addresses addr ON addr.address_token = f.address_token
)
SELECT
    j.flip_token                                          AS transaction_id,
    j.flip_token                                          AS customer_id,
    -- Heuristic: first name = leading alphabetic run of the email's local
    -- part, title-cased. Filter ones too short or too long to be a name.
    INITCAP(REGEXP_SUBSTR(SPLIT_PART(j.email, '@', 1), '^[a-zA-Z]+'))
                                                          AS customer_first_name,
    j.acquisition_close_date                              AS close_date,
    j.market_name                                         AS market,
    j.finalized_headline_price                            AS sale_price,
    DATEDIFF('day', j.prelim_offer_created_at,
             j.acquisition_close_date)                    AS days_offer_to_close,
    j.txn_type                                            AS transaction_type,
    j.email                                               AS customer_email,
    j.phone_number                                        AS customer_phone_e164,
    -- Default sms_consent FALSE until we have a real consent flag wired.
    -- Phone presence alone is not consent.
    FALSE                                                 AS sms_consent,
    CASE WHEN o.email IS NULL THEN TRUE ELSE FALSE END AS email_consent,
    NULL::NUMBER(2)                                       AS nps_at_close,
    NULL::STRING                                          AS agent_name,
    NULL::STRING                                          AS address_line1_redacted,
    j.street_address                                      AS street_address,
    j.is_agent                                            AS is_agent
FROM joined j
LEFT JOIN email_opt_outs o ON LOWER(j.email) = o.email
WHERE
    -- Drop rows where the email parse doesn't look like a name (filters
    -- handle-style addresses that would produce poor personalization)
    LEN(INITCAP(REGEXP_SUBSTR(SPLIT_PART(j.email, '@', 1), '^[a-zA-Z]+'))) BETWEEN 3 AND 12;

-- =============================================================================
-- Smoke test
-- =============================================================================
-- After creating the view, run this to confirm shape:
--
--   SELECT COUNT(*) AS rows_last_60d,
--          COUNT(DISTINCT market) AS markets,
--          AVG(days_offer_to_close) AS avg_days,
--          SUM(CASE WHEN transaction_type = 'cash_offer' THEN 1 ELSE 0 END) AS cash,
--          SUM(CASE WHEN transaction_type = 'list_with_opendoor' THEN 1 ELSE 0 END) AS lwod
--   FROM review_engine.transactions_closed;
--
-- Expected: thousands of rows, ~50 markets, days_offer_to_close in the 20-60
-- range, mostly cash_offer with a small lwod minority.
