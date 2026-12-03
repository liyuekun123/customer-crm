"""Background/manual synchronization of ordinary inbound email into CRM.

Phase 7 only ingests and links messages. It never sends mail and never performs AI
reply analysis. Disabled by default until production mailbox behavior is verified.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from db import get_conn, now_str
import email_mcp_client as EMC
import email_reply_service as ERS
import referral_workflow_service as RFS
import company_runtime_scope as SCOPE
import email_imap_batch as BATCH
import multi_sales_legacy_imap_cutover_m713 as CUTOVER


_FOLDER = os.environ.get("EMAIL_REPLY_FOLDER", "INBOX").strip() or "INBOX"
_INTERVAL = max(30.0, float(os.environ.get("EMAIL_REPLY_SYNC_INTERVAL", "120")))
_ENABLED = os.environ.get("EMAIL_REPLY_SYNC_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
_LIMIT = max(1, min(int(os.environ.get("EMAIL_REPLY_SYNC_LIMIT", "20")), 100))
_BOOTSTRAP_LOOKBACK = max(1, min(int(os.environ.get("EMAIL_REPLY_BOOTSTRAP_LOOKBACK", "20")), 200))
_MAILBOX_SCOPE_ID = os.environ.get("CRM_MAILBOX_ID", "").strip().lower()
_SCOPE = f"replies:{_FOLDER}" + (":" + _MAILBOX_SCOPE_ID if _MAILBOX_SCOPE_ID else "")
_stop = threading.Event()
_thread: threading.Thread | None = None
_sync_lock = threading.Lock()


def _ensure_state(conn) -> dict[str, Any]:
    from database_access import sql_for
    conn.execute(
        sql_for(
            conn,
            sqlite="""INSERT OR IGNORE INTO email_sync_state
               (scope,folder,uidvalidity,last_uid,last_sync_at,last_error,updated_at)
               VALUES (?,?,NULL,0,NULL,NULL,?)""",
            pg="""INSERT INTO email_sync_state
               (scope,folder,uidvalidity,last_uid,last_sync_at,last_error,updated_at)
               VALUES (%s,%s,NULL,0,NULL,NULL,%s)
               ON CONFLICT (scope) DO NOTHING""",
        ),
        (_SCOPE, _FOLDER, now_str()),
    )
    return dict(conn.execute(
        "SELECT * FROM email_sync_state WHERE scope=?", (_SCOPE,)
    ).fetchone())


def _set_state(conn, *, last_uid: int | None = None, uidvalidity: str | None = None,
               last_error: str | None = None, synced: bool = False) -> None:
    state = _ensure_state(conn)
    uid = int(state.get("last_uid") or 0) if last_uid is None else int(last_uid)
    validity = state.get("uidvalidity") if uidvalidity is None else uidvalidity
    sync_at = now_str() if synced else state.get("last_sync_at")
    conn.execute(
        """UPDATE email_sync_state
           SET uidvalidity=?, last_uid=?, last_sync_at=?, last_error=?, updated_at=?
           WHERE scope=?""",
        (validity, uid, sync_at, last_error, now_str(), _SCOPE),
    )


def sync_once(*, limit: int | None = None) -> dict[str, Any]:
    # Never consume the same physical mailbox with both the historical global
    # cursor and the signed, per-account worker. A mere enable flag is not
    # enough: a validated two-stream cursor handoff is required.
    if CUTOVER.legacy_scanner_frozen(get_conn):
        return {"ok":False,"blocked":"signed_account_inbound_cutover",
                "checked":0,"applied":0,"folder":_FOLDER}
    # Legacy global IMAP cursor must never process multiple employees' inboxes.
    # Multi-account inbound requires per-account cursor + authenticated ingestion.
    if os.environ.get('CRM_MULTI_USER_AUTH') == '1':
        return {'ok':False,'blocked':'multi_account_inbound_not_activated',
                'checked':0,'applied':0,'folder':_FOLDER}
    with _sync_lock:
        conn = get_conn()
        try:
            state = _ensure_state(conn)
            conn.commit()
            after_uid = int(state.get("last_uid") or 0)
        finally:
            conn.close()

        try:
            stored_validity = str(state.get("uidvalidity") or "")
            if not stored_validity:
                bootstrap = EMC.imap_bootstrap(folder=_FOLDER, lookback=_BOOTSTRAP_LOOKBACK)
                current_validity = str(bootstrap.get("uidvalidity") or "")
                after_uid = int(bootstrap.get("after_uid") or 0)
            else:
                bootstrap = None
                current_validity = stored_validity

            scan = EMC.reply_scan(
                folder=_FOLDER, after_uid=after_uid, limit=limit or _LIMIT,
            )
            scanned_validity = str(scan.get("uidvalidity") or current_validity)
            if current_validity and scanned_validity and scanned_validity != current_validity:
                bootstrap = EMC.imap_bootstrap(folder=_FOLDER, lookback=_BOOTSTRAP_LOOKBACK)
                current_validity = str(bootstrap.get("uidvalidity") or scanned_validity)
                after_uid = int(bootstrap.get("after_uid") or 0)
                scan = EMC.reply_scan(
                    folder=_FOLDER, after_uid=after_uid, limit=limit or _LIMIT,
                )
            else:
                current_validity = scanned_validity
            records = BATCH.checked_records(scan, after_uid=after_uid, expected_validity=current_validity)
        except EMC.EmailMCPError as e:
            conn = get_conn()
            try:
                _set_state(conn, last_error=str(e), synced=True)
                conn.commit()
            finally:
                conn.close()
            return {
                "ok": False, "folder": _FOLDER, "after_uid": after_uid,
                "checked": 0, "applied": 0, "error": str(e),
            }

        summary = {
            "ok": True, "folder": _FOLDER, "after_uid": after_uid,
            "uidvalidity": current_validity, "checked": 0,
            "applied": 0, "unmatched": 0, "ambiguous": 0,
            "duplicates": 0, "auto_replies": 0, "bounces_skipped": 0,
            "ignored": 0, "referrals_handled": 0, "referral_drafts": 0,
            "referral_errors": 0, "last_uid": after_uid, "stopped_on_error": False,
            "referrals_deferred": 0,
            "bootstrap": bool(bootstrap), "batch_limit": limit or _LIMIT,
        }
        for record in records:
            uid_raw = str(record.get("uid") or "")
            if not uid_raw.isdigit():
                summary["stopped_on_error"] = True
                summary["error"] = f"invalid IMAP uid: {uid_raw!r}"
                break
            uid = int(uid_raw)
            summary["checked"] += 1

            if record.get("kind") == "error":
                summary["stopped_on_error"] = True
                summary["error"] = str(record.get("error") or f"IMAP UID {uid} read failed")
                break

            conn = get_conn()
            try:
                kind = record.get("kind")
                if kind in {"reply", "auto_reply", "mailbox_only"}:
                    evidence = dict(record)
                    evidence.setdefault("folder", _FOLDER)
                    evidence.setdefault("imap_uidvalidity", current_validity)
                    evidence.setdefault("uid", uid_raw)
                    result = ERS.ingest_reply(conn, evidence)
                    if kind == "auto_reply":
                        summary["auto_replies"] += 1
                    if result.get("duplicate"):
                        summary["duplicates"] += 1
                    else:
                        status = result.get("match_status") or "unmatched"
                        summary[status] = summary.get(status, 0) + 1
                    if (
                        kind == "reply"
                        and not result.get("duplicate")
                        and result.get("match_status") == "applied"
                        and result.get("customer_id")
                        and result.get("event_id")
                    ):
                        try:
                            if SCOPE.cutover_safe_mode():
                                summary["referrals_deferred"] += 1
                                referral = {}
                            else:
                                referral = RFS.process_customer_referral(
                                    conn,
                                    customer_id=result["customer_id"],
                                    source_channel="email",
                                    source_event_id=result["event_id"],
                                    source_contact_id=result.get("contact_id"),
                                    source_inbound_id=result.get("id"),
                                    review_task_id=result.get("reply_task_id"),
                                )
                            if referral.get("handled"):
                                summary["referrals_handled"] += 1
                            if referral.get("email_outbox_id"):
                                summary["referral_drafts"] += 1
                        except Exception as referral_error:
                            summary["referral_errors"] += 1
                            print("[referral-email]", result.get("id"), referral_error)
                elif kind == "bounce":
                    # Phase 6 owns DSN handling; phase 7 must never duplicate it as a reply.
                    summary["bounces_skipped"] += 1
                else:
                    summary["ignored"] += 1

                _set_state(
                    conn, last_uid=uid, uidvalidity=current_validity,
                    last_error=None, synced=True,
                )
                conn.commit()
                summary["last_uid"] = uid
            except Exception as e:
                conn.rollback()
                summary["stopped_on_error"] = True
                summary["error"] = f"UID {uid}: {e}"
                break
            finally:
                conn.close()

        if summary["stopped_on_error"]:
            conn = get_conn()
            try:
                _set_state(
                    conn, last_uid=summary["last_uid"], uidvalidity=current_validity,
                    last_error=summary.get("error"), synced=True,
                )
                conn.commit()
            finally:
                conn.close()
            summary["ok"] = False
        elif not records:
            conn = get_conn()
            try:
                _set_state(
                    conn, last_uid=after_uid, uidvalidity=current_validity, last_error=None, synced=True,
                )
                conn.commit()
                summary["last_uid"] = after_uid
            finally:
                conn.close()

        summary["at"] = now_str()
        return summary


def status(*, recent_limit: int = 40) -> dict[str, Any]:
    conn = get_conn()
    try:
        state = _ensure_state(conn)
        conn.commit()
        counts = {
            r["match_status"]: r["n"]
            for r in conn.execute(
                "SELECT match_status, COUNT(*) n FROM email_inbound GROUP BY match_status"
            )
        }
        recent = [
            dict(r) for r in conn.execute(
                """SELECT i.*, c.name customer_name, ct.name contact_name
                   FROM email_inbound i
                   LEFT JOIN customers c ON c.id=i.customer_id
                   LEFT JOIN contacts ct ON ct.id=i.contact_id
                   ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC, i.id DESC
                   LIMIT ?""",
                (max(1, min(int(recent_limit), 100)),),
            )
        ]
        for row in recent:
            for key in ("references_json", "to_json", "cc_json", "attachments_json"):
                try:
                    row[key[:-5] if key.endswith("_json") else key] = json.loads(row.get(key) or "[]")
                except Exception:
                    pass
        return {
            "ok": True, "enabled": _ENABLED,
            "thread_alive": bool(_thread and _thread.is_alive()),
            "folder": _FOLDER,
            "interval_seconds": _INTERVAL, "limit": _LIMIT,
            "bootstrap_lookback": _BOOTSTRAP_LOOKBACK,
            "state": state, "counts": counts, "recent": recent,
        }
    finally:
        conn.close()


def _loop() -> None:
    import release_drain as DRAIN
    # Run once immediately on startup/reload, then keep the configured cadence.
    # This matters in local development where uvicorn --reload may restart the
    # worker before a 10-minute initial wait ever completes.
    while not _stop.is_set():
        try:
            DRAIN.run("crm",sync_once)
        except Exception as e:
            print("[email-reply-sync]", e)
        if _stop.wait(_INTERVAL):
            break


def start() -> None:
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-email-reply-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
