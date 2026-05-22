-- =============================================================================
-- snowflake provisioning for the post-close review engine
-- =============================================================================
-- ALREADY RUN BY OPENDOOR DATA TEAM. This file is the original ask; what they
-- actually provisioned is documented below for reference. If you ever need to
-- re-provision (e.g. in staging), follow the actual layout, not this file's
-- original wording.
--
-- WHAT THE DATA TEAM ACTUALLY DID:
--   * role: REVIEW_ENGINE_RW_ROLE  (note the trailing _ROLE, opendoor convention)
--   * schema: DWH.REVIEW_ENGINE    (inside the existing DWH database, NOT a new
--                                   REVIEW_ENGINE database as originally drafted
--                                   below)
--   * grants on the four DWH source tables as listed in section 3 below
--
-- DOWNSTREAM IMPACT:
--   * `.env.example` uses SNOWFLAKE_DATABASE=DWH, SNOWFLAKE_ROLE=REVIEW_ENGINE_RW_ROLE
--   * sql/001_initial_schema.sql creates tables in DWH.REVIEW_ENGINE
--   * sql/002_source_view.sql creates DWH.REVIEW_ENGINE.transactions_closed
-- =============================================================================
--
-- Original intent (kept for reference; the actual provisioning differs):
--   * create a service role REVIEW_ENGINE_RW
--   * create a dedicated database REVIEW_ENGINE for the engine's own tables
--   * grant select on the four source tables the pipeline reads
--   * grant the role to garbo so they can deploy + verify
-- =============================================================================

USE ROLE SECURITYADMIN;  -- needed to create roles + grant to users

-- 1. role + warehouse usage
CREATE ROLE IF NOT EXISTS REVIEW_ENGINE_RW;
GRANT USAGE ON WAREHOUSE INTERACTIVE_WH TO ROLE REVIEW_ENGINE_RW;
-- (swap to a dedicated warehouse later if send volume warrants. for now
--  INTERACTIVE_WH is fine for the 15-min cron passes.)

GRANT ROLE REVIEW_ENGINE_RW TO USER "GARBO.HU@OPENDOOR.COM";


-- 2. engine's own database (engine writes here)
USE ROLE SYSADMIN;

CREATE DATABASE IF NOT EXISTS REVIEW_ENGINE
  COMMENT = 'post-close review engine: journey state, sends, sentiment, attributed reviews';
GRANT USAGE ON DATABASE REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;
GRANT CREATE SCHEMA ON DATABASE REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;

-- the engine creates its own schema (REVIEW_ENGINE.REVIEW_ENGINE) via
-- 001_initial_schema.sql, but we pre-create it so we can grant default
-- privileges right away:
CREATE SCHEMA IF NOT EXISTS REVIEW_ENGINE.REVIEW_ENGINE;
GRANT USAGE ON SCHEMA REVIEW_ENGINE.REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;
GRANT CREATE TABLE, CREATE VIEW ON SCHEMA REVIEW_ENGINE.REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT, INSERT, UPDATE, DELETE, REFERENCES
  ON ALL TABLES IN SCHEMA REVIEW_ENGINE.REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT, INSERT, UPDATE, DELETE, REFERENCES
  ON FUTURE TABLES IN SCHEMA REVIEW_ENGINE.REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT ON ALL VIEWS IN SCHEMA REVIEW_ENGINE.REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT ON FUTURE VIEWS IN SCHEMA REVIEW_ENGINE.REVIEW_ENGINE TO ROLE REVIEW_ENGINE_RW;


-- 3. read access on the four source tables
-- if any of these schemas are owned by a different role, the relevant owner
-- needs to run these grants (or transfer them to SYSADMIN). everything is in
-- DWH so SYSADMIN may already have the implicit access.

GRANT USAGE ON DATABASE DWH TO ROLE REVIEW_ENGINE_RW;
GRANT USAGE ON SCHEMA DWH.ACQUISITION              TO ROLE REVIEW_ENGINE_RW;
GRANT USAGE ON SCHEMA DWH.DW                       TO ROLE REVIEW_ENGINE_RW;
GRANT USAGE ON SCHEMA DWH.DATA_MART_SELLER         TO ROLE REVIEW_ENGINE_RW;
GRANT USAGE ON SCHEMA DWH.CUSTOMER                 TO ROLE REVIEW_ENGINE_RW;

GRANT SELECT ON TABLE DWH.ACQUISITION.ACQ_L2_FLIP_DETAILS
  TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT ON TABLE DWH.DW.AX_LEADS
  TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT ON TABLE DWH.DATA_MART_SELLER.LWOD_CONTRACTS
  TO ROLE REVIEW_ENGINE_RW;
GRANT SELECT ON TABLE DWH.CUSTOMER.SUBSCRIPTIONS
  TO ROLE REVIEW_ENGINE_RW;


-- =============================================================================
-- verification (run after the grants above)
-- =============================================================================
-- as the admin:
SHOW GRANTS TO ROLE REVIEW_ENGINE_RW;

-- as garbo (after refresh):
--   USE ROLE REVIEW_ENGINE_RW;
--   USE WAREHOUSE INTERACTIVE_WH;
--   USE DATABASE REVIEW_ENGINE;
--   USE SCHEMA REVIEW_ENGINE;
--   SELECT COUNT(*) FROM DWH.ACQUISITION.ACQ_L2_FLIP_DETAILS WHERE acquisition_close_date >= DATEADD('day', -7, CURRENT_DATE);
--   SELECT COUNT(*) FROM DWH.DW.AX_LEADS WHERE created_at >= DATEADD('day', -7, CURRENT_DATE);
--   SELECT COUNT(*) FROM DWH.DATA_MART_SELLER.LWOD_CONTRACTS;
--   SELECT COUNT(*) FROM DWH.CUSTOMER.SUBSCRIPTIONS;
-- all four should return a row count, not an error.


-- =============================================================================
-- when the engine moves to production (separate service account)
-- =============================================================================
-- create a dedicated service user, grant the role to it, and use that user's
-- credentials in the kubernetes secret. example:
--
--   USE ROLE SECURITYADMIN;
--   CREATE USER REVIEW_ENGINE_SVC
--     PASSWORD = '<generated>'
--     DEFAULT_ROLE = REVIEW_ENGINE_RW
--     DEFAULT_WAREHOUSE = INTERACTIVE_WH
--     COMMENT = 'service account for post-close review engine';
--   GRANT ROLE REVIEW_ENGINE_RW TO USER REVIEW_ENGINE_SVC;
--
-- then use REVIEW_ENGINE_SVC + that password in SNOWFLAKE_USER / SNOWFLAKE_PASSWORD
-- and remove garbo's user-level grant if no longer needed for ad-hoc debugging.
