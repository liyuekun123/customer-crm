"""Bounded, evidence-based recovery for the 2026-11-19 signature rewrite.

The former global-signature save overwrote Alex/Iris personal signatures and
stripped the original quote from some outbound-parent follow-ups. It did NOT
remove RFC headers or the archived SENT parent. `recover_all` restores both
the frozen sender signature and visible quote from verified historical data,
without changing authored text, envelope, thread headers or review status.
It cannot approve, schedule or send any message.

Always plan/dry-run first. Applying updates is an explicit operator action;
the caller owns the transaction, including commit/rollback and backup policy.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import email_outbox_service as EOS
import email_reply_builder as ERB
import email_signature_service as SIGNATURE
import multi_sales_mailbox as MAILBOX
import multi_sales_sent_parent_proof as PARENT
import services as SV
from db import now_str


SIGNATURE_EVENT = "2026-11-19 14:08:07"
QUOTE_MARKER = "------------------ Original Message ------------------"


def recover(conn: sqlite3.Connection, *, apply: bool = False,
            event_time: str = SIGNATURE_EVENT) -> dict[str, Any]:
    """Return audit-joined candidates; optionally restore verified quotes only.

    Neither body text previously overwritten outside the quote nor historical
    HTML formatting can be inferred. Do not claim a full byte-level rollback.
    """
    audited = conn.execute("""
        SELECT DISTINCT o.* FROM email_outbox o
        JOIN change_log c ON c.entity='email_outbox'
          AND c.entity_id=o.id AND c.field='signature'
          AND c.actor='web' AND c.changed_at=?
        ORDER BY o.id
    """, (event_time,)).fetchall()
    results: list[dict[str, Any]] = []
    plans: list[tuple[dict, dict, str, str, str]] = []
    for source in audited:
        row = dict(source)
        item: dict[str, Any] = {"id": row["id"], "result": "unaffected"}
        results.append(item)
        if row.get("reply_to_inbound_id"):
            item["result"] = "inbound_quote_not_targeted"
            continue
        if not row.get("in_reply_to"):
            item["result"] = "non_thread_draft"
            continue
        if QUOTE_MARKER in str(row.get("body_text") or "") and \
                "<blockquote" in str(row.get("body_html") or "").lower():
            item["result"] = "quote_already_present"
            continue
        if (QUOTE_MARKER in str(row.get("body_text") or "") or
                "<blockquote" in str(row.get("body_html") or "").lower()):
            item["result"] = "partial_quote_requires_review"
            continue
        if (row.get("status") != "awaiting_approval" or
                row.get("approval_status") != "awaiting_approval" or
                row.get("updated_at") != event_time or
                any(row.get(k) for k in (
                    "sent_at", "smtp_message_id", "email_mcp_msgid",
                    "crm_event_id", "scheduled_at",
                    "transport_job_account_id"))):
            item["result"] = "state_changed_or_dispatched"
            continue
        if not row.get("body_text") or not row.get("body_html") or \
                row.get("content_hash") != EOS.compute_content_hash(row):
            item["result"] = "payload_not_verifiable"
            continue
        parent_rows = conn.execute("""
            SELECT * FROM email_outbox WHERE smtp_message_id=?
              AND customer_id=?
        """, (row["in_reply_to"], row["customer_id"])).fetchall()
        if len(parent_rows) != 1:
            item["result"] = "original_sent_parent_not_unique"
            continue
        parent = dict(parent_rows[0])
        # Outbox parents have `to_addr` and `sent_at`, not inbound-style
        # `to_json` / `received_at_bj`. Supply their REAL stored fields for
        # the readable quote, preserving the actual outgoing recipient.
        acct = conn.execute(
            "SELECT address_normalized FROM channel_accounts WHERE id=?",
            (row.get("mailbox_account_id"),),
        ).fetchone()
        quote_parent = {
            **parent,
            "to_json": json.dumps([parent["to_addr"]]),
            "received_at_bj": parent.get("sent_at"),
            "from_addr": acct["address_normalized"] if acct else "",
        }
        try:
            body, html = ERB.append_parent_quote_preserving_existing(
                row["body_text"], row["body_html"], quote_parent)
        except ValueError:
            item["result"] = "original_quote_render_failed"
            continue
        after = {**row, "body_text": body, "body_html": html}
        verified = PARENT.exact_parent(conn, after)
        if not verified or verified["id"] != parent["id"]:
            item["result"] = "original_parent_proof_failed"
            continue
        new_hash = EOS.compute_content_hash(after)
        item.update(result="restorable", parent_id=parent["id"])
        plans.append((row, parent, body, html, new_hash))
    if apply:
        for old, parent, body, html, new_hash in plans:
            changed = conn.execute("""
                UPDATE email_outbox
                   SET body_text=?,body_html=?,content_hash=?,updated_at=?
                 WHERE id=? AND status='awaiting_approval'
                   AND approval_status='awaiting_approval'
                   AND content_hash=? AND body_text=? AND body_html=?
                   AND updated_at=? AND in_reply_to=? AND references_json=?
                   AND sent_at IS NULL AND smtp_message_id IS NULL
                   AND email_mcp_msgid IS NULL AND crm_event_id IS NULL
                   AND scheduled_at IS NULL
                   AND transport_job_account_id IS NULL
            """, (body, html, new_hash, now_str(),
                  old["id"], old["content_hash"], old["body_text"],
                  old["body_html"], old["updated_at"], old["in_reply_to"],
                  old["references_json"])).rowcount
            if changed != 1:
                raise RuntimeError(
                    f"Concurrent change during signature thread repair: {old['id']}; rollback"
                )
            SV.log_change(
                conn, "email_outbox", old["id"], "thread_quote_restored",
                old["content_hash"], new_hash,
                reason="恢复签名批量重写误删的真实已发件引用，不修改线程头、审批或调度",
                actor="signature_thread_repair",
                evidence={"verified_sent_parent": parent["id"],
                          "signature_event": event_time},
            )
    return {
        "signature_event": event_time,
        "audited": len(audited),
        "threaded": sum(bool(x["in_reply_to"]) and not x["reply_to_inbound_id"]
                        for x in (dict(r) for r in audited)),
        "restorable": len(plans),
        "updated": len(plans) if apply else 0,
        "sent": False, "approved": False,
        "items": results,
    }


def _legacy_parent_proven(conn: sqlite3.Connection, row: dict, parent: dict) -> bool:
    """Visual-quote recovery for old UNBOUND Alex drafts; never grants approval.

    Production's 4193 thread/send proof appropriately requires a frozen mailbox
    and will continue to hold these old drafts for human identity migration.
    """
    mid = str(row.get("in_reply_to") or "")
    if (row.get("mailbox_account_id") or parent.get("mailbox_account_id")
            or row.get("sales_owner_user_id") not in (None, "usr_alex")
            or parent.get("sales_owner_user_id") not in (None, "usr_alex")
            or not re.fullmatch(r"<[A-Za-z0-9._%+@-]{3,250}@lanjingchemical\.com>", mid)
            or parent.get("smtp_message_id") != mid
            or parent.get("status") not in ("sent", "sent_archive_failed")
            or parent.get("smtp_status") not in ("sent", "accepted")
            or parent.get("delivery_status") != "smtp_accepted_all"
            or parent.get("archive_status") != "archived"
            or not parent.get("sent_at") or not parent.get("email_mcp_msgid")
            or parent.get("customer_id") != row.get("customer_id")
            or not row.get("contact_id") or row["contact_id"] != parent.get("contact_id")
            or not row.get("to_addr") or str(row["to_addr"]).casefold() !=
                str(parent.get("to_addr") or "").casefold()
            or not str(row.get("subject") or "").lower().startswith("re:")
            or PARENT._conversation_subject(row["subject"]) !=
                PARENT._conversation_subject(parent.get("subject"))
            or (row.get("created_at") and parent["sent_at"] > row["created_at"])):
        return False
    try:
        refs = json.loads(row.get("references_json") or "[]")
        history = json.loads(parent.get("references_json") or "[]")
    except (TypeError, ValueError):
        return False
    if not isinstance(refs, list) or not isinstance(history, list) or \
            refs != [*(str(x) for x in history), mid]:
        return False
    return conn.execute("SELECT COUNT(*) FROM email_outbox WHERE smtp_message_id=?",
                        (mid,)).fetchone()[0] == 1


def recover_all(conn: sqlite3.Connection, *, apply: bool = False,
                event_time: str = SIGNATURE_EVENT) -> dict[str, Any]:
    """Repair the whole audited signature event, including cross-mailbox drift.

    The global save rewrote personally signed Alex/Iris drafts. Replacing the
    exact NEW global signature with that account's frozen and currently proven
    signature repairs both MIME alternatives; missing quotes are then restored
    from the unique accepted/archived SENT parent. All user-authored bytes and
    existing quotes are preserved after the signature. Never change owner,
    mailbox, envelope, headers, approval, held state, or scheduling.
    """
    settings = conn.execute("""SELECT * FROM email_signature_settings
        WHERE company_id='LANJING'""").fetchone()
    audit = conn.execute("""SELECT old_value,new_value FROM change_log
        WHERE entity='email_signature_settings' AND entity_id='LANJING'
          AND field='signature_text' AND changed_at=?
        ORDER BY id DESC LIMIT 1""", (event_time,)).fetchone()
    if not settings or not audit or audit["new_value"] != settings["signature_text"]:
        raise ValueError("Global signature has changed since the event; refuse ambiguous repair")
    global_text = str(settings["signature_text"] or "")
    global_html = str(settings["signature_html"] or "")
    prior_text = str(audit["old_value"] or "")
    prior_html = SIGNATURE.render_signature_html(prior_text, bool(settings["show_logo"]))
    rows = conn.execute("""SELECT DISTINCT o.* FROM email_outbox o
        JOIN change_log c ON c.entity='email_outbox' AND c.entity_id=o.id
          AND c.field='signature' AND c.actor='web' AND c.changed_at=?
        ORDER BY o.id""", (event_time,)).fetchall()
    items: list[dict[str, Any]] = []
    plans: list[tuple[dict, str, str, str, str | None]] = []
    for raw in rows:
        old = dict(raw)
        item: dict[str, Any] = {"id": old["id"], "result": "unclassified"}
        items.append(item)
        if (old.get("status") != "awaiting_approval" or
                old.get("approval_status") != "awaiting_approval" or
                any(old.get(k) for k in (
                    "sent_at", "smtp_message_id", "email_mcp_msgid",
                    "crm_event_id", "scheduled_at", "transport_job_account_id"))):
            item["result"] = "state_changed_or_dispatched"
            continue
        if not old.get("body_text") or not old.get("body_html") or \
                old.get("content_hash") != EOS.compute_content_hash(old):
            item["result"] = "payload_checksum_invalid"
            continue
        account_id = old.get("mailbox_account_id")
        if account_id:
            try:
                personal = MAILBOX.signature_snapshot(conn, account_id)
            except MAILBOX.MailboxIdentityError:
                item["result"] = "frozen_mailbox_signature_unavailable"
                continue
            if old.get("signature_snapshot_hash") != personal["snapshot_hash"]:
                item["result"] = "frozen_signature_version_changed"
                continue
            target_text, target_html = personal["signature_text"], personal["signature_html"]
        else:
            target_text, target_html = prior_text, prior_html
        text = str(old["body_text"])
        html = str(old["body_html"])
        # This exact global signature was inserted by the audited bad save.
        # A single instance before any quote is essential: never replace text
        # inside a buyer's historical email or a later independent edit.
        authored_text = text.split(QUOTE_MARKER, 1)[0]
        quote_html_marker = '<br><div class="gmail_quote"'
        authored_html = html.split(quote_html_marker, 1)[0]
        if (not global_text or not global_html or
                text.count(global_text) != 1 or html.count(global_html) != 1 or
                not authored_text.rstrip().endswith(global_text) or
                global_html not in authored_html):
            item["result"] = "signature_suffix_modified_after_event"
            continue
        body = text.replace(global_text, target_text, 1)
        rendered = html.replace(global_html, target_html, 1)
        parent_id = None
        if old.get("in_reply_to") and not old.get("reply_to_inbound_id"):
            has_text_quote = QUOTE_MARKER in body
            has_html_quote = "<blockquote" in rendered.lower()
            if has_text_quote != has_html_quote:
                item["result"] = "partial_thread_quote_requires_review"
                continue
            parents = conn.execute("""SELECT * FROM email_outbox
                WHERE smtp_message_id=? AND customer_id=?""",
                (old["in_reply_to"], old["customer_id"])).fetchall()
            if len(parents) != 1:
                item["result"] = "archived_sent_parent_not_unique"
                continue
            parent = dict(parents[0])
            parent_id = parent["id"]
            if not has_text_quote:
                account = conn.execute("""SELECT address_normalized
                    FROM channel_accounts WHERE id=?""", (account_id,)).fetchone()
                quote_source = {
                    **parent, "to_json": json.dumps([parent["to_addr"]]),
                    "received_at_bj": parent.get("sent_at"),
                    "from_addr": account["address_normalized"] if account else
                                 "alex@lanjingchemical.com",
                }
                try:
                    body, rendered = ERB.append_parent_quote_preserving_existing(
                        body, rendered, quote_source)
                except ValueError:
                    item["result"] = "quote_render_failed"
                    continue
            proof_row = {**old, "body_text": body, "body_html": rendered}
            if account_id:
                proven = PARENT.exact_parent(conn, proof_row)
                if not proven or proven["id"] != parent_id:
                    item["result"] = "sent_parent_proof_failed"
                    continue
            elif not _legacy_parent_proven(conn, proof_row, parent):
                item["result"] = "unbound_legacy_parent_proof_failed"
                continue
        after = {**old, "body_text": body, "body_html": rendered}
        # One final MIME-signature check against the actual account snapshot
        # (or audited old default). The production worker runs with the real
        # Lanjing brand; offline cross-brand fixtures still verify their exact
        # suffix replacement separately.
        import luoke_business_context as LBC
        if LBC.PUBLIC_BRAND == "lanjing" and not EOS.signature_payload_consistent(after, conn):
            item["result"] = "restored_signature_validation_failed"
            continue
        digest = EOS.compute_content_hash(after)
        if digest == old["content_hash"]:
            item["result"] = "already_repaired"
            continue
        item.update(result="restorable", correction=(
            "signature_and_quote" if parent_id and QUOTE_MARKER not in text else
            "signature_only"), parent_id=parent_id)
        plans.append((old, body, rendered, digest, parent_id))
    if apply:
        for old, body, rendered, digest, parent_id in plans:
            changed = conn.execute("""UPDATE email_outbox
                  SET body_text=?,body_html=?,content_hash=?,updated_at=?
                WHERE id=? AND status='awaiting_approval'
                  AND approval_status='awaiting_approval'
                  AND content_hash=? AND body_text=? AND body_html=?
                  AND updated_at=? AND in_reply_to IS ? AND references_json IS ?
                  AND sent_at IS NULL AND smtp_message_id IS NULL
                  AND email_mcp_msgid IS NULL AND crm_event_id IS NULL
                  AND scheduled_at IS NULL AND transport_job_account_id IS NULL""",
                (body, rendered, digest, now_str(), old["id"], old["content_hash"],
                 old["body_text"], old["body_html"], old["updated_at"],
                 old["in_reply_to"], old["references_json"])).rowcount
            if changed != 1:
                raise RuntimeError(f"Concurrent draft modification: {old['id']}; rollback")
            SV.log_change(conn, "email_outbox", old["id"],
                          "signature_event_repaired", old["content_hash"], digest,
                          reason="恢复原账号签名和真实已发件引用；保持线程头、发件账号、人工审批及留置状态",
                          actor="signature_event_repair",
                          evidence={"signature_event": event_time,
                                    "verified_sent_parent": parent_id})
    return {
        "signature_event": event_time, "audited": len(rows),
        "restorable": len(plans), "updated": len(plans) if apply else 0,
        "thread_quotes": sum(item.get("correction") == "signature_and_quote"
                             for item in items),
        "sent": False, "approved": False, "items": items,
    }
