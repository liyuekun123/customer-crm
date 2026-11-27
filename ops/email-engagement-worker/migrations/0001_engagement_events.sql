-- Independent Cloudflare D1 event ledger. No CRM customer identity or mailbox data.
-- Queue acknowledgement follows a successful INSERT; CRM sync is asynchronous.
CREATE TABLE IF NOT EXISTS engagement_events (
  event_id TEXT PRIMARY KEY,
  token_hash TEXT NOT NULL CHECK(length(token_hash) = 64),
  kind TEXT NOT NULL CHECK(kind IN ('open', 'click')),
  observed_at_utc TEXT NOT NULL,
  method TEXT NOT NULL CHECK(method IN ('GET', 'HEAD')),
  bot_suspected INTEGER NOT NULL DEFAULT 0 CHECK(bot_suspected IN (0, 1)),
  captured_at_utc TEXT NOT NULL,
  sync_status TEXT NOT NULL DEFAULT 'pending' CHECK(sync_status IN ('pending', 'synced', 'failed')),
  attempt_count INTEGER NOT NULL DEFAULT 0,
  next_retry_at INTEGER NOT NULL DEFAULT 0,
  synced_at_utc TEXT,
  last_error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_engagement_pending
  ON engagement_events(sync_status, next_retry_at, observed_at_utc);
CREATE INDEX IF NOT EXISTS idx_engagement_synced
  ON engagement_events(sync_status, synced_at_utc);
