"""M1 additive multi-sales identity and fixed customer ownership.

No transport or dispatch side effects. Legacy ownership backfill is explicit,
one-time, and transaction-controlled. Never infer real sender from sales owner.
"""
from __future__ import annotations

import os
import sqlite3

ALEX_ID = "usr_alex"
ALEX_EMAIL_ACCOUNT_ID = "mail_alex_lanjing"
ALEX_WA_ACCOUNT_ID = "wa_alex_13153268158"
LEGACY_BACKFILL_ID = "legacy_alex_20261029_v1"


class AssignmentError(RuntimeError):
    pass


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    from database_access import table_columns
    return table_columns(conn, table)


def _add_fields(conn: sqlite3.Connection, table: str, fields: tuple[tuple[str, str], ...]) -> None:
    cols = _columns(conn, table)
    if not cols:
        return
    for field, ddl in fields:
        if field not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {field} {ddl}")


def seed_bootstrap(conn) -> None:
    """Idempotent Alex baseline user/channel/preference seed (SQLite and PG)."""
    from database_access import sql_for
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO crm_users(id,username,display_name,role,status)
                    VALUES(?, 'alexli', 'Alex Li', 'admin', 'active')""",
            pg="""INSERT INTO crm_users(id,username,display_name,role,status)
                    VALUES(%s, 'alexli', 'Alex Li', 'admin', 'active')
                    ON CONFLICT (id) DO NOTHING""",
        ),
        (ALEX_ID,),
    )
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO channel_accounts(
        id,company_id,channel,address_normalized,display_name,verification_status,enabled)
        VALUES(?, 'LANJING','email','alex@lanjingchemical.com','Alex Li','legacy_unverified',0)""",
            pg="""INSERT INTO channel_accounts(
        id,company_id,channel,address_normalized,display_name,verification_status,enabled)
        VALUES(%s, 'LANJING','email','alex@lanjingchemical.com','Alex Li','legacy_unverified',0)
        ON CONFLICT (id) DO NOTHING""",
        ),
        (ALEX_EMAIL_ACCOUNT_ID,),
    )
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO channel_accounts(
        id,company_id,channel,address_normalized,display_name,verification_status,enabled)
        VALUES(?, 'LANJING','whatsapp','+8613153268158','Alex Li','legacy_user_asserted',0)""",
            pg="""INSERT INTO channel_accounts(
        id,company_id,channel,address_normalized,display_name,verification_status,enabled)
        VALUES(%s, 'LANJING','whatsapp','+8613153268158','Alex Li','legacy_user_asserted',0)
        ON CONFLICT (id) DO NOTHING""",
        ),
        (ALEX_WA_ACCOUNT_ID,),
    )
    for account_id in (ALEX_EMAIL_ACCOUNT_ID, ALEX_WA_ACCOUNT_ID):
        conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO user_channel_bindings(user_id,account_id,permission,is_default)
                        VALUES(?,?,'owner',1)""",
                pg="""INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default)
                        VALUES(%s,%s,'owner',1)
                        ON CONFLICT DO NOTHING""",
            ),
            (ALEX_ID, account_id),
        )
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO crm_user_preferences(
        user_id,default_email_account_id,default_wa_account_id) VALUES(?,?,?)""",
            pg="""INSERT INTO crm_user_preferences(
        user_id,default_email_account_id,default_wa_account_id) VALUES(%s,%s,%s)
        ON CONFLICT (user_id) DO NOTHING""",
        ),
        (ALEX_ID, ALEX_EMAIL_ACCOUNT_ID, ALEX_WA_ACCOUNT_ID),
    )


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Only additive DDL and non-secret Alex bootstrap; safe to rerun."""
    from database_access import db_dialect
    if db_dialect(conn) == "postgresql":
        seed_bootstrap(conn)
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_users(
        id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','sales')),
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended')),
        credential_ref TEXT, session_version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS channel_accounts(
        id TEXT PRIMARY KEY, company_id TEXT NOT NULL,
        channel TEXT NOT NULL CHECK(channel IN ('email','whatsapp')),
        address_normalized TEXT NOT NULL, display_name TEXT,
        transport_key TEXT, verification_status TEXT NOT NULL DEFAULT 'unverified',
        health_status TEXT NOT NULL DEFAULT 'unknown',
        enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
        verified_at TEXT,
        UNIQUE(company_id,channel,address_normalized)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS user_channel_bindings(
        user_id TEXT NOT NULL REFERENCES crm_users(id),
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        permission TEXT NOT NULL DEFAULT 'owner' CHECK(permission IN ('owner','delegate')),
        is_default INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0,1)),
        active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
        PRIMARY KEY(user_id,account_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS customer_assignment_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id TEXT NOT NULL REFERENCES customers(id),
        old_user_id TEXT REFERENCES crm_users(id),
        new_user_id TEXT NOT NULL REFERENCES crm_users(id),
        assignment_source TEXT NOT NULL,
        performed_by_user_id TEXT REFERENCES crm_users(id),
        reason TEXT, assigned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_customer_assignment_customer
        ON customer_assignment_history(customer_id,assigned_at)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS activity_attribution(
        event_id TEXT PRIMARY KEY REFERENCES events(id),
        sales_owner_user_id TEXT REFERENCES crm_users(id),
        actor_user_id TEXT REFERENCES crm_users(id),
        channel_account_id TEXT REFERENCES channel_accounts(id),
        execution_actor TEXT, attribution_method TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    # Every new interaction gets a stable sales-owner snapshot even while
    # legacy worker writers are not yet passing actor/account IDs. This records
    # ownership at event creation, not a claim of the actual message sender.
    conn.execute("""CREATE TRIGGER IF NOT EXISTS trg_event_sales_owner_snapshot
        AFTER INSERT ON events
        WHEN EXISTS (
            SELECT 1 FROM customers c WHERE c.id=NEW.customer_id
              AND c.owner_user_id IS NOT NULL
        )
        BEGIN
            INSERT OR IGNORE INTO activity_attribution(
                event_id,sales_owner_user_id,execution_actor,attribution_method
            )
            SELECT NEW.id,c.owner_user_id,'event_source_unverified','owner_at_event_creation'
              FROM customers c WHERE c.id=NEW.customer_id;
        END""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_identity_migrations(
        migration_id TEXT PRIMARY KEY, executed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        customer_count INTEGER NOT NULL, event_count INTEGER NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_signatures(
        account_id TEXT PRIMARY KEY REFERENCES channel_accounts(id),
        signature_text TEXT NOT NULL, signature_html TEXT NOT NULL,
        show_logo INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 1,
        updated_by_user_id TEXT REFERENCES crm_users(id),
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS mailbox_transport_profiles(
        mailbox_account_id TEXT PRIMARY KEY REFERENCES channel_accounts(id),
        provider_type TEXT, imap_host TEXT, imap_port INTEGER, smtp_host TEXT,
        smtp_port INTEGER, credential_ref TEXT, transport_key TEXT,
        status TEXT NOT NULL DEFAULT 'unconfigured', version INTEGER NOT NULL DEFAULT 1
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS whatsapp_transport_profiles(
        wa_account_id TEXT PRIMARY KEY REFERENCES channel_accounts(id),
        bridge_id TEXT, session_profile_ref TEXT, queue_namespace TEXT,
        credential_ref TEXT, status TEXT NOT NULL DEFAULT 'unconfigured',
        version INTEGER NOT NULL DEFAULT 1
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS email_suspended_outbox_reviews(
        email_id TEXT PRIMARY KEY REFERENCES email_outbox(id),
        owner_user_id TEXT NOT NULL REFERENCES crm_users(id),
        mailbox_account_id TEXT REFERENCES channel_accounts(id),
        original_job_id TEXT,
        original_status TEXT NOT NULL,
        review_state TEXT NOT NULL DEFAULT 'needs_review'
          CHECK(review_state IN ('needs_review','remote_cancelled','externally_sent','unresolved')),
        remote_status TEXT,
        last_checked_at TEXT,
        resolved_by_user_id TEXT REFERENCES crm_users(id),
        resolved_at TEXT,
        explanation TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_email_suspended_review_owner
                    ON email_suspended_outbox_reviews(owner_user_id,review_state)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_sales_onboarding_audit(
        id TEXT PRIMARY KEY,
        actor_user_id TEXT NOT NULL REFERENCES crm_users(id),
        subject_user_id TEXT NOT NULL REFERENCES crm_users(id),
        mailbox_account_id TEXT REFERENCES channel_accounts(id),
        event_type TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_notification_user_receipts(
        notification_id TEXT NOT NULL REFERENCES crm_notifications(id) ON DELETE CASCADE,
        user_id TEXT NOT NULL REFERENCES crm_users(id),
        seen_occurrence_count INTEGER NOT NULL DEFAULT 0,
        read_at TEXT NOT NULL,
        PRIMARY KEY(notification_id,user_id)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_crm_notification_user_receipts_user
                    ON crm_notification_user_receipts(user_id,notification_id)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_user_preferences(
        user_id TEXT PRIMARY KEY REFERENCES crm_users(id),
        default_email_account_id TEXT REFERENCES channel_accounts(id),
        default_wa_account_id TEXT REFERENCES channel_accounts(id),
        dashboard_scope TEXT NOT NULL DEFAULT 'mine'
    )""")
    # Old whatsapp_inbound has UNIQUE(customer_phone,message_key), which cannot
    # distinguish messages from two separate company WA accounts.
    conn.execute("""CREATE TABLE IF NOT EXISTS wa_account_message_receipts(
        wa_account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        customer_phone_e164 TEXT NOT NULL,
        message_key TEXT NOT NULL,
        event_id TEXT REFERENCES events(id),
        source_hash TEXT NOT NULL,
        observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(wa_account_id,customer_phone_e164,message_key),
        UNIQUE(source_hash)
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_wa_profile_queue_namespace
                    ON whatsapp_transport_profiles(queue_namespace)
                    WHERE queue_namespace IS NOT NULL""")
    # M6-03 account-scoped IMAP cursors/receipts are intentionally separate
    # from legacy email_sync_state. Never advance a different user's UID.
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_sync_cursors(
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        stream TEXT NOT NULL CHECK(stream IN ('replies','bounces')),
        folder TEXT NOT NULL,
        uidvalidity TEXT,
        last_uid INTEGER NOT NULL DEFAULT 0 CHECK(last_uid >= 0),
        last_sync_at TEXT,
        last_error TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(account_id,stream,folder)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_message_receipts(
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        stream TEXT NOT NULL CHECK(stream IN ('replies','bounces')),
        folder TEXT NOT NULL,
        uidvalidity TEXT NOT NULL,
        uid INTEGER NOT NULL CHECK(uid>=0),
        event_id TEXT REFERENCES events(id),
        observed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(account_id,stream,folder,uidvalidity,uid)
    )""")
    # Account-bound unresolved inbound is retained under its real receiver.
    # Never mutate customers when thread or message ownership is uncertain.
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_inbound_review(
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        stream TEXT NOT NULL CHECK(stream IN ('replies','bounces')),
        folder TEXT NOT NULL,
        uidvalidity TEXT NOT NULL,
        uid INTEGER NOT NULL,
        reason TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'needs_review',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(account_id,stream,folder,uidvalidity,uid)
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_email_account_inbound_review_status
                    ON email_account_inbound_review(account_id,status,created_at)""")
    _add_fields(conn, "email_inbound", (
        ("mailbox_account_id", "TEXT REFERENCES channel_accounts(id)"),
    ))
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_sync_leases(
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        stream TEXT NOT NULL CHECK(stream IN ('replies','bounces')),
        folder TEXT NOT NULL,
        lease_token TEXT,
        worker_id TEXT,
        lease_expires_at INTEGER NOT NULL DEFAULT 0,
        last_run_at TEXT,
        last_result_json TEXT,
        last_error TEXT,
        PRIMARY KEY(account_id,stream,folder)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_sync_runs(
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        stream TEXT NOT NULL,
        folder TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL,
        checked INTEGER NOT NULL DEFAULT 0,
        applied INTEGER NOT NULL DEFAULT 0,
        quarantined INTEGER NOT NULL DEFAULT 0,
        error_code TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS email_account_inbound_review_actions(
        id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL REFERENCES channel_accounts(id),
        stream TEXT NOT NULL,
        folder TEXT NOT NULL,
        uidvalidity TEXT NOT NULL,
        uid INTEGER NOT NULL,
        actor_user_id TEXT NOT NULL REFERENCES crm_users(id),
        action TEXT NOT NULL,
        target_user_id TEXT REFERENCES crm_users(id),
        customer_id TEXT REFERENCES customers(id),
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    _add_fields(conn,"email_account_inbound_review",(
        ("assigned_user_id","TEXT REFERENCES crm_users(id)"),
        ("linked_customer_id","TEXT REFERENCES customers(id)"),
        ("resolved_by_user_id","TEXT REFERENCES crm_users(id)"),
        ("resolved_at","TEXT"),
        ("resolution_reason","TEXT"),
    ))
    _add_fields(conn, "email_bounces", (
        ("mailbox_account_id", "TEXT REFERENCES channel_accounts(id)"),
    ))
    _add_fields(conn, "customers", (
        ("owner_user_id", "TEXT REFERENCES crm_users(id)"),
        ("assignment_source", "TEXT"),
        ("assigned_by_user_id", "TEXT REFERENCES crm_users(id)"),
        ("assigned_at", "TEXT"),
    ))
    _add_fields(conn, "tasks", (
        ("assigned_user_id", "TEXT REFERENCES crm_users(id)"),
        ("created_by_user_id", "TEXT REFERENCES crm_users(id)"),
        ("outbound_account_id", "TEXT REFERENCES channel_accounts(id)"),
    ))
    _add_fields(conn, "email_outbox", (
        ("sales_owner_user_id", "TEXT REFERENCES crm_users(id)"),
        ("created_by_user_id", "TEXT REFERENCES crm_users(id)"),
        ("approved_by_user_id", "TEXT REFERENCES crm_users(id)"),
        ("mailbox_account_id", "TEXT REFERENCES channel_accounts(id)"),
        ("sender_identity_hash", "TEXT"),
        ("signature_snapshot_hash", "TEXT"),
        ("transport_job_account_id", "TEXT REFERENCES channel_accounts(id)"),
    ))
    _add_fields(conn, "whatsapp_outbox", (
        ("sales_owner_user_id", "TEXT REFERENCES crm_users(id)"),
        ("created_by_user_id", "TEXT REFERENCES crm_users(id)"),
        ("approved_by_user_id", "TEXT REFERENCES crm_users(id)"),
        ("wa_account_id", "TEXT REFERENCES channel_accounts(id)"),
        ("sender_identity_hash", "TEXT"),
        ("transport_job_account_id", "TEXT REFERENCES channel_accounts(id)"),
    ))
    # Push devices were historically company-global. Preserve legacy rows
    # unbound; an unknown device cannot automatically become any employee.
    _add_fields(conn, "web_push_subscriptions", (
        ("user_id", "TEXT REFERENCES crm_users(id)"),
    ))
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_web_push_subscription_user
                    ON web_push_subscriptions(user_id,enabled)""")
    _add_fields(conn, "email_inbound", (("mailbox_account_id", "TEXT REFERENCES channel_accounts(id)"),))
    _add_fields(conn, "whatsapp_inbound", (("wa_account_id", "TEXT REFERENCES channel_accounts(id)"),))
    seed_bootstrap(conn)


def _active_user(conn: sqlite3.Connection, user_id: str, *, repository=None) -> None:
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn)
    row = repo._lookup('owner_status',*(user_id,)).fetchone()
    if row is None or row[0] != "active":
        raise AssignmentError("Sales user is missing or suspended")


def trusted_new_customer_actor(request=None, *, automated: bool = False) -> tuple[str, str]:
    """Read future authenticated server request state. Never trust request body/headers.

    Existing single-login runtime has only Alex and stays explicit legacy mode.
    Multi-user mode must fail closed until its server-side session middleware exists.
    """
    if automated:
        return ALEX_ID, "system_default_alex"
    actor = getattr(getattr(request, "state", None), "crm_user_id", None)
    if actor:
        return str(actor), "manual_create"
    if os.environ.get("CRM_MULTI_USER_AUTH", "0") == "1":
        raise AssignmentError("Verified employee session required for ownership")
    return ALEX_ID, "legacy_single_user"


def assign_new_customer(conn: sqlite3.Connection, customer_id: str, *,
                        user_id: str, source: str, performed_by_user_id: str | None = None, repository=None) -> bool:
    """Only first owner wins; caller owns the same transaction as customer insert."""
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    _active_user(conn, user_id,repository=repo)
    row = repo._lookup('customer_owner',*(customer_id,)).fetchone()
    if row is None:
        raise AssignmentError("Customer does not exist")
    if row[0]:
        if row[0] != user_id:
            raise AssignmentError("Existing customer belongs to a different sales user")
        return False
    from db import now_str
    changed = repo._lookup('assign_owner',*(user_id, source, performed_by_user_id, now_str(), user_id, customer_id)).rowcount
    if not changed:
        raise AssignmentError("Concurrent ownership assignment conflict")
    repo._lookup('assignment_history',*(customer_id, user_id, source, performed_by_user_id, "initial_customer_assignment"))
    return True


def handoff_blockers(conn:sqlite3.Connection,customer_id:str)->dict:
    """Read-only preflight for uncompleted activity bound to previous sender."""
    email=conn.execute("""SELECT COUNT(*) FROM email_outbox
        WHERE customer_id=? AND COALESCE(status,'unknown') NOT IN
        ('sent','sent_archive_failed','cancelled','rejected','expired')""",
        (customer_id,)).fetchone()[0]
    wa=conn.execute("""SELECT COUNT(*) FROM whatsapp_outbox
        WHERE customer_id=? AND COALESCE(status,'unknown') NOT IN
        ('sent','cancelled','rejected','expired')""",
        (customer_id,)).fetchone()[0]
    automated=conn.execute("""SELECT COUNT(*) FROM tasks
        WHERE customer_id=? AND status='open' AND (
            COALESCE(is_send,0)<>0 OR outbound_account_id IS NOT NULL
            OR COALESCE(worker_state,'manual_only')<>'manual_only')""",
        (customer_id,)).fetchone()[0]
    return {"email":email,"whatsapp":wa,"worker_tasks":automated,
            "safe":not any((email,wa,automated))}


def transfer_customer(conn: sqlite3.Connection, customer_id: str, *,
                      to_user_id: str, performed_by_user_id: str,
                      reason: str) -> dict:
    """Explicit, transaction-owned transfer. Reject unresolved old-channel work.

    The owner switch affects future work only. Already-sent messages and
    original sender accounts remain immutable. Caller commits/rolls back.
    """
    _active_user(conn, performed_by_user_id)
    actor = conn.execute("SELECT role FROM crm_users WHERE id=?",
                         (performed_by_user_id,)).fetchone()
    if not actor or actor[0] != "admin":
        raise AssignmentError("Only administrators may transfer existing customers")
    _active_user(conn, to_user_id)
    if len(str(reason or "").strip()) < 4:
        raise AssignmentError("A clear business handoff reason is required")
    row = conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                       (customer_id,)).fetchone()
    if not row or not row[0]:
        raise AssignmentError("Customer owner missing; complete baseline attribution")
    old_owner = row[0]
    if old_owner == to_user_id:
        return {"changed": False, "owner_user_id": old_owner}
    blockers=handoff_blockers(conn,customer_id)
    if not blockers["safe"]:
        raise AssignmentError(
            "旧账号仍有未结束的邮件、WhatsApp 或自动任务；请先结清后重试转交"
        )
    from db import now_str
    new_name = conn.execute("SELECT display_name FROM crm_users WHERE id=?",
                            (to_user_id,)).fetchone()[0]
    now = now_str()
    count = conn.execute(
        """UPDATE customers SET owner_user_id=?,owner=?,assignment_source='explicit_handoff',
           assigned_by_user_id=?,assigned_at=?,updated_at=?
           WHERE id=? AND owner_user_id=?""",
        (to_user_id,new_name,performed_by_user_id,now,now,customer_id,old_owner),
    ).rowcount
    if count != 1:
        raise AssignmentError("Customer owner changed concurrently")
    # Reassign open administrative/research tasks, but never rewrite prior
    # external sender, approvals, queued jobs or historical timeline events.
    reassigned = conn.execute(
        """UPDATE tasks SET assigned_user_id=?
           WHERE customer_id=? AND status='open'
             AND (assigned_user_id=? OR assigned_user_id IS NULL)
             AND COALESCE(is_send,0)=0 AND outbound_account_id IS NULL
             AND COALESCE(worker_state,'manual_only')='manual_only'""",
        (to_user_id,customer_id,old_owner),
    ).rowcount
    conn.execute(
        """INSERT INTO customer_assignment_history(
           customer_id,old_user_id,new_user_id,assignment_source,
           performed_by_user_id,reason,assigned_at)
           VALUES(?,?,?,'explicit_handoff',?,?,?)""",
        (customer_id,old_owner,to_user_id,performed_by_user_id,reason.strip(),now),
    )
    return {"changed": True, "previous_owner_user_id": old_owner,
            "owner_user_id": to_user_id, "open_tasks_reassigned": reassigned}


def backfill_legacy_alex(conn: sqlite3.Connection) -> dict:
    """One-time explicit backfill ONLY; no legacy source/Outbox status rewriting."""
    ensure_schema(conn)
    if conn.execute("SELECT 1 FROM crm_identity_migrations WHERE migration_id=?",
                    (LEGACY_BACKFILL_ID,)).fetchone():
        return {"already_applied": True, "changed": 0}
    conn.execute("SAVEPOINT multi_sales_m1_legacy")
    try:
        from db import now_str
        now = now_str()
        count = conn.execute("UPDATE customers SET owner_user_id=?, assignment_source='legacy_alex', "
                             "assigned_at=? WHERE owner_user_id IS NULL", (ALEX_ID,now)).rowcount
        conn.execute("UPDATE customers SET owner='Alex Li' WHERE owner_user_id=? "
                     "AND (owner IS NULL OR TRIM(owner)='')", (ALEX_ID,))
        conn.execute("""INSERT INTO customer_assignment_history(
            customer_id,old_user_id,new_user_id,assignment_source,reason)
            SELECT id,NULL,?,'legacy_alex','migration_20261029' FROM customers
            WHERE owner_user_id=?
            AND NOT EXISTS (SELECT 1 FROM customer_assignment_history h WHERE h.customer_id=customers.id)""",
            (ALEX_ID,ALEX_ID))
        conn.execute("UPDATE tasks SET assigned_user_id=? WHERE assigned_user_id IS NULL",(ALEX_ID,))
        conn.execute("UPDATE email_outbox SET sales_owner_user_id=? WHERE sales_owner_user_id IS NULL",(ALEX_ID,))
        conn.execute("UPDATE whatsapp_outbox SET sales_owner_user_id=? WHERE sales_owner_user_id IS NULL",(ALEX_ID,))
        conn.execute("UPDATE whatsapp_outbox SET wa_account_id=? WHERE wa_account_id IS NULL",
                     (ALEX_WA_ACCOUNT_ID,))
        from database_access import sql_for
        conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO activity_attribution(
                    event_id,sales_owner_user_id,channel_account_id,attribution_method,execution_actor)
                    SELECT id,?,CASE WHEN channel='whatsapp' THEN ? ELSE NULL END,
                    'legacy_default','legacy_event' FROM events""",
                pg="""INSERT INTO activity_attribution(
                    event_id,sales_owner_user_id,channel_account_id,attribution_method,execution_actor)
                    SELECT id,%s,CASE WHEN channel='whatsapp' THEN %s ELSE NULL END,
                    'legacy_default','legacy_event' FROM events
                    ON CONFLICT (event_id) DO NOTHING""",
            ),
            (ALEX_ID,ALEX_WA_ACCOUNT_ID),
        )
        n_events=conn.execute("SELECT COUNT(*) FROM activity_attribution").fetchone()[0]
        conn.execute("""INSERT INTO crm_identity_migrations(migration_id,customer_count,event_count)
                        VALUES(?,?,?)""",(LEGACY_BACKFILL_ID,count,n_events))
        conn.execute("RELEASE SAVEPOINT multi_sales_m1_legacy")
        return {"already_applied": False, "changed": count,"activity_attributions": n_events}
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT multi_sales_m1_legacy")
        conn.execute("RELEASE SAVEPOINT multi_sales_m1_legacy")
        raise
