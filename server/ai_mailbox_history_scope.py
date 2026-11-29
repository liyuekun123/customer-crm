"""Owner-scoped historical mail for V3 and automatic follow-up; read-only.

Old Alex 4192 mail has no mailbox_account_id. Only independently proved
archived SMTP success and an inbound matched to that exact parent may cross
the 4192 -> 4193 storage boundary. No other employee inherits Alex's mail.
"""
import sqlite3


def has_personal_columns(conn):
    try:
        cols={r[1] for r in conn.execute("PRAGMA table_info(email_outbox)")}
        return {"mailbox_account_id","sales_owner_user_id",
                "smtp_status","delivery_status","archive_status"}<=cols
    except sqlite3.DatabaseError:
        return False


def owner_account(conn,customer_id,owner_user_id,*,repository=None):
    import multi_sales_email_policy as POLICY
    try:
        sender=POLICY.ai_sender_context(conn,customer_id,repository=repository.identity_store if repository else None)
    except Exception:
        if repository is not None:raise
        return None
    if not sender or sender.get("user_id")!=owner_user_id:
        return None
    return sender.get("mailbox_account_id")


def scoped_history(conn,customer_id,owner_user_id,mailbox_account_id,*,repository=None):
    """None means bare synthetic schema; production lacking verified ID is empty."""
    if repository is None and not has_personal_columns(conn):
        return None
    empty={"sent":[],"inbound":[],"event_ids":[]}
    if not mailbox_account_id or not owner_user_id:
        return empty
    owner=repository.owner(customer_id) if repository else conn.execute(
        "SELECT owner_user_id FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not owner or owner[0]!=owner_user_id:
        return empty
    from multi_sales_sent_parent_proof import (
        verified_current_alex_account,verified_legacy_alex_source)
    legacy_alex=verified_current_alex_account(
        conn,owner_user_id,mailbox_account_id,repository=repository)
    sent=[]
    for r in (repository.sent(customer_id) if repository else conn.execute(
        """SELECT * FROM email_outbox WHERE customer_id=?
           AND status IN ('sent','sent_archive_failed') AND sent_at IS NOT NULL
           ORDER BY sent_at DESC,id DESC""",(customer_id,))):
        row=dict(r)
        native=(row.get("mailbox_account_id")==mailbox_account_id
                and row.get("sales_owner_user_id")==owner_user_id)
        legacy=(legacy_alex and verified_legacy_alex_source(
            conn,row,customer_id=customer_id,contact_id=row.get("contact_id"),
            to_addr=row.get("to_addr"),owner_user_id=owner_user_id,
            mailbox_account_id=mailbox_account_id,repository=repository))
        if native or legacy:
            sent.append(row)
    old_parents={r["id"]:r for r in sent
                 if r.get("mailbox_account_id") is None}
    inbound=[]
    for r in (repository.inbound(customer_id) if repository else conn.execute(
        """SELECT * FROM email_inbound WHERE customer_id=?
           AND match_status IN ('applied','matched')
           ORDER BY received_at_bj DESC,id DESC""",(customer_id,))):
        row=dict(r)
        parent=old_parents.get(row.get("outbox_id"))
        legacy=(parent and row.get("mailbox_account_id") is None
                and row.get("contact_id")==parent.get("contact_id")
                and str(row.get("from_addr") or "").strip().casefold()
                   ==str(parent.get("to_addr") or "").strip().casefold())
        if row.get("mailbox_account_id")==mailbox_account_id or legacy:
            inbound.append(row)
    ids=list(dict.fromkeys(
        str(r["crm_event_id"]) for r in sent if r.get("crm_event_id")))
    ids.extend(str(r["event_id"]) for r in inbound
               if r.get("event_id") and r["event_id"] not in ids)
    return {"sent":sent,"inbound":inbound,"event_ids":ids}
