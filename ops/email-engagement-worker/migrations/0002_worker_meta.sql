-- Store Worker operational metadata (e.g. cron heartbeat) in D1 instead of KV
-- to avoid consuming the shared 1,000/day free-tier Workers KV write cap.
CREATE TABLE IF NOT EXISTS worker_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at_utc TEXT NOT NULL
);
