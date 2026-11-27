-- Lanjing CRM email engagement T1 migration (applied 2026-11-17)
-- Owner explicitly approved executing additive production migration with no backup.
-- Only creates isolated tables and indexes. Does not alter existing customer state.
-- Use PRAGMA foreign_keys=ON and a single approved migration transaction.
CREATE TABLE IF NOT EXISTS email_engagement_permissions (
 contact_id TEXT PRIMARY KEY REFERENCES contacts(id),
 customer_id TEXT NOT NULL REFERENCES customers(id),
 allowed INTEGER NOT NULL DEFAULT 0 CHECK(allowed IN (0,1)),
 legal_basis TEXT NOT NULL,
 policy_version TEXT NOT NULL,
 evidence_ref TEXT NOT NULL,
 recorded_by TEXT NOT NULL,
 recorded_at_utc TEXT NOT NULL,
 expires_at_utc TEXT,
 revoked_at_utc TEXT
);
CREATE TABLE IF NOT EXISTS email_engagement_manifests (
 email_id TEXT PRIMARY KEY REFERENCES email_outbox(id) ON DELETE CASCADE,
 customer_id TEXT NOT NULL REFERENCES customers(id),
 contact_id TEXT NOT NULL REFERENCES contacts(id),
 sender_user_id TEXT NOT NULL,
 rendered_hash TEXT NOT NULL,
 policy_version TEXT NOT NULL,
 render_version TEXT NOT NULL DEFAULT 'engagement-v1',
 created_at_utc TEXT NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1,
 revoked_at_utc TEXT
);
CREATE TABLE IF NOT EXISTS email_engagement_links (
 link_id TEXT PRIMARY KEY,
 email_id TEXT NOT NULL REFERENCES email_engagement_manifests(email_id) ON DELETE CASCADE,
 destination_url TEXT NOT NULL,
 product_category TEXT NOT NULL DEFAULT '',
 grade_hint TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS email_engagement_tokens (
 token_hash TEXT PRIMARY KEY,
 email_id TEXT NOT NULL REFERENCES email_engagement_manifests(email_id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('open','click')),
 link_id TEXT REFERENCES email_engagement_links(link_id),
 expires_at_utc TEXT NOT NULL,
 revoked_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_engagement_tokens_email ON email_engagement_tokens(email_id);
CREATE TABLE IF NOT EXISTS email_engagement_observations (
 event_id TEXT PRIMARY KEY,
 email_id TEXT NOT NULL REFERENCES email_engagement_manifests(email_id),
 customer_id TEXT NOT NULL REFERENCES customers(id),
 contact_id TEXT NOT NULL REFERENCES contacts(id),
 kind TEXT NOT NULL CHECK(kind IN ('open','click')),
 link_id TEXT REFERENCES email_engagement_links(link_id),
 observed_at_utc TEXT NOT NULL,
 bot_suspected INTEGER NOT NULL DEFAULT 0,
 source TEXT NOT NULL DEFAULT 'edge',
 confidence TEXT NOT NULL DEFAULT 'low',
 dedup_key TEXT NOT NULL UNIQUE,
 created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_engagement_customer_time
 ON email_engagement_observations(customer_id,observed_at_utc);
CREATE INDEX IF NOT EXISTS idx_engagement_email_time
 ON email_engagement_observations(email_id,observed_at_utc);
CREATE TABLE IF NOT EXISTS email_engagement_rollups (
 email_id TEXT PRIMARY KEY REFERENCES email_engagement_manifests(email_id),
 first_open_utc TEXT,
 last_open_utc TEXT,
 open_requests INTEGER NOT NULL DEFAULT 0,
 unique_open_windows INTEGER NOT NULL DEFAULT 0,
 click_requests INTEGER NOT NULL DEFAULT 0,
 qualified_clicks INTEGER NOT NULL DEFAULT 0,
 unique_clicked_links INTEGER NOT NULL DEFAULT 0,
 last_click_utc TEXT,
 updated_at_utc TEXT NOT NULL
);
