-- The global tables. Day-partitioned tables (arrivals_YYYY_MM_DD, dwells_, eta_samples_, segment_runs_, snapshots_)
-- are created by the poller as days begin (src/d1.js ddl) and dropped by the compactor after the retention window.
-- Keep this in step with GLOBAL_DDL in src/d1.js.

CREATE TABLE IF NOT EXISTS alerts (
  alert_id TEXT, alert_type TEXT, planned INTEGER, cause_category TEXT, created_at REAL, updated_at REAL,
  active_start REAL, active_end REAL, routes TEXT, stops TEXT, header TEXT, description TEXT, last_seen_ts REAL,
  active_start_key TEXT NOT NULL DEFAULT '', first_seen_ts REAL, row_hash TEXT,
  PRIMARY KEY (alert_id, active_start_key) ON CONFLICT REPLACE
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS alerts_seen ON alerts (last_seen_ts);

-- one row per poller tick
CREATE TABLE IF NOT EXISTS polls (ts REAL PRIMARY KEY, feeds_ok INTEGER, feeds_total INTEGER, rows INTEGER, ms REAL, errors TEXT);

-- (kind, day) pairs written since their last compaction
CREATE TABLE IF NOT EXISTS dirty_days (tbl TEXT NOT NULL, day TEXT NOT NULL, since_ts REAL, last_ts REAL, rows INTEGER, PRIMARY KEY (tbl, day));

-- what the compactor wrote to R2, when, and how big
CREATE TABLE IF NOT EXISTS compactions (ts REAL, tbl TEXT, day TEXT, rows INTEGER, bytes INTEGER, ms REAL, final INTEGER);
