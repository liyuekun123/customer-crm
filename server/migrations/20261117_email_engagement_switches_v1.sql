-- Manual, additive production migration; existing tracking records are untouched.
-- Missing rows mean ON for the switch preference. Privacy / contact permission
-- and the runtime owner_test/live gate remain independent and unchanged.
CREATE TABLE IF NOT EXISTS email_engagement_global_switch (
 id INTEGER PRIMARY KEY CHECK(id=1),
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 updated_by TEXT NOT NULL,
 updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_engagement_customer_switches (
 customer_id TEXT PRIMARY KEY REFERENCES customers(id),
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 updated_by TEXT NOT NULL,
 updated_at_utc TEXT NOT NULL
);
