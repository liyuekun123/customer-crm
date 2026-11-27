"""Read-only mailbox inspection using the exact CRM matchers, without ingesting.

Never call ingest_reply/ingest_bounce here: they may close tasks or cancel
external schedules. Rolling back their SQLite transaction is not a dry run.
"""
from __future__ import annotations

import email_bounce_service as BOUNCES
import email_bounce_sync as BSYNC
import email_imap_batch as BATCH
import email_mcp_client as EMC
import email_reply_service as REPLIES
import email_reply_sync as RSYNC
from db import get_conn
from lanjing_initial_outreach_service import _scope


def _scan(module, scanner, state, limit):
    validity = str(state.get("uidvalidity") or "")
    after_uid = int(state.get("last_uid") or 0)
    bootstrap = not validity
    if bootstrap:
        start = EMC.imap_bootstrap(folder=module._FOLDER, lookback=module._BOOTSTRAP_LOOKBACK)
        validity = str(start.get("uidvalidity") or "")
        after_uid = int(start.get("after_uid") or 0)
    scan = scanner(folder=module._FOLDER, after_uid=after_uid, limit=limit)
    if str(scan.get("uidvalidity") or "") != validity:
        start = EMC.imap_bootstrap(folder=module._FOLDER, lookback=module._BOOTSTRAP_LOOKBACK)
        validity = str(start.get("uidvalidity") or "")
        after_uid = int(start.get("after_uid") or 0)
        scan = scanner(folder=module._FOLDER, after_uid=after_uid, limit=limit)
        bootstrap = True
    records = BATCH.checked_records(scan, after_uid=after_uid, expected_validity=validity)
    return records, validity, after_uid, bootstrap


def _reply_match(conn, record, folder, validity):
    existing = conn.execute(
        "SELECT 1 FROM email_inbound WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=?",
        (folder, validity, str(record["uid"])),
    ).fetchone()
    message_id = REPLIES._mid(record.get("message_id"))
    if not existing and message_id:
        existing = conn.execute("SELECT 1 FROM email_inbound WHERE message_id_norm=?", (message_id,)).fetchone()
    return {"status": "duplicate"} if existing else REPLIES._match(conn, record)


def preview(kind="replies", limit=20):
    if kind not in {"replies", "bounces"}:
        raise ValueError("Unsupported mailbox preview kind")
    module = RSYNC if kind == "replies" else BSYNC
    scanner = EMC.reply_scan if kind == "replies" else EMC.bounce_scan
    limit = max(1, min(int(limit), 100))
    conn = get_conn()
    try:
        _scope(conn)
        conn.execute("PRAGMA query_only=ON")
        found = conn.execute("SELECT * FROM email_sync_state WHERE scope=?", (module._SCOPE,)).fetchone()
        state = dict(found) if found else {}
    finally:
        conn.close()
    records, validity, after_uid, bootstrap = _scan(module, scanner, state, limit)
    rows = []
    stopped = False
    conn = get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        for record in records:
            if record.get("kind") == "error":
                rows.append({"uid": str(record["uid"]), "kind": "error", "match_status": "read_error",
                             "error": str(record.get("error") or "Mailbox read failed")[:500]})
                stopped = True
                break
            base = {"uid": str(record["uid"]), "kind": record.get("kind"),
                    "from_addr": record.get("from_addr"), "subject": str(record.get("subject") or "")[:300]}
            if kind == "replies" and record.get("kind") in {"reply", "auto_reply", "mailbox_only"}:
                match = _reply_match(conn, record, module._FOLDER, validity)
                rows.append({**base, "match_status": match["status"], "match_method": match.get("method"),
                             "customer_id": match.get("customer_id")})
            elif kind == "bounces" and record.get("kind") == "bounce":
                for bounce in record.get("bounces") or []:
                    permanence = BOUNCES.classify_permanent_bounce(bounce)
                    existing = conn.execute(
                        "SELECT 1 FROM email_bounces WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=? AND recipient=?",
                        (module._FOLDER, validity, str(record["uid"]), BOUNCES._email(bounce.get("recipient"))),
                    ).fetchone()
                    match = BOUNCES._find_outbound(conn, bounce) if permanence["permanent"] else {"status": "needs_review"}
                    rows.append({**base, "recipient": bounce.get("recipient"), "permanent": permanence["permanent"],
                                 "match_status": "duplicate" if existing else match["status"],
                                 "customer_id": (match.get("outbox") or {}).get("customer_id") or match.get("customer_id")})
            else:
                rows.append({**base, "match_status": "needs_review" if record.get("kind") == "unparsed_bounce" else "ignored"})
    finally:
        conn.close()
    counts = {}
    for row in rows:
        counts[row["match_status"]] = counts.get(row["match_status"], 0) + 1
    return {"ok": not stopped, "company_id": "LANJING", "kind": kind, "preview_only": True,
            "data_written": False, "cursor_advanced": False, "approved": False, "sent": False,
            "folder": module._FOLDER, "uidvalidity": validity, "after_uid": after_uid,
            "stored_last_uid": int(state.get("last_uid") or 0), "bootstrap": bootstrap,
            "checked": len(records), "counts": counts, "items": rows, "stopped_on_error": stopped}
