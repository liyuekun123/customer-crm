"""Background/manual pull synchronization from durable Email MCP jobs into CRM.

Every CRM email is queried first by external_id (= email_outbox.id), so even an immediate send
whose HTTP response timed out can be reconciled without resending it. Legacy rows may fall back to msgid.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from email.utils import getaddresses
from typing import Any
from zoneinfo import ZoneInfo

from db import get_conn, now_str
import email_mcp_client as EMC
import email_result_service as ERS
import multi_sales_mailbox as MULTI_MAIL
import multi_sales_personal_job_client_m646 as PERSONAL_RECEIPT
import multi_sales_personal_result_gate as PERSONAL_RESULT_GATE
import multi_sales_personal_result_apply as PERSONAL_RESULT_APPLY
import multi_sales_personal_4193_terminal_reconciler as PERSONAL_TERMINAL
import multi_sales_personal_sent_verifier as PERSONAL_SENT_VERIFIER
import multi_sales_step4_transport as UNIFIED_TRANSPORT
import multi_sales_identity as SALES_ID


_INTERVAL = max(5.0, float(os.environ.get("EMAIL_RESULT_SYNC_INTERVAL", "15")))
_ENABLED = os.environ.get("EMAIL_RESULT_SYNC_ENABLED", "1").strip().lower() not in {"0", "false", "no"}
_stop = threading.Event()
_thread: threading.Thread | None = None
_sync_lock = threading.Lock()
_batch_lock = threading.Lock()


def _address_set(value) -> set[str]:
    values=value if isinstance(value,(list,tuple,set)) else [value]
    return {
        address.strip().lower()
        for _,address in getaddresses([str(x) for x in values if x])
        if address.strip()
    }


def _verify_sent_archive(conn, row, result) -> tuple[dict[str,Any] | None,str | None]:
    """Verify the exact accepted Message-ID is visible once in Alex's Sent folder."""
    message_id=str(row.get("smtp_message_id") or "").strip()
    if not message_id or str(result.get("smtp_message_id") or "").strip()!=message_id:
        return None,"SMTP Message-ID missing or differs from the CRM accepted send"
    expected_sender=str(os.environ.get("CRM_MAILBOX_ID") or "").strip().lower()
    if not expected_sender:
        return None,"configured Alex mailbox identity is missing"
    expected_to=_address_set(row.get("to_addr"))
    expected_cc=_address_set(row.get("cc"))
    if not expected_to:
        return None,"CRM recipient is missing"
    try:
        references=json.loads(row.get("references_json") or "[]")
    except (TypeError,ValueError):
        return None,"CRM References snapshot is invalid"
    if not isinstance(references,list):
        return None,"CRM References snapshot is not a list"
    try:
        search=EMC.history_search(
            folder="Sent",
            criterion=f'HEADER Message-ID "{message_id}"',
            limit=3,
        )
    except EMC.EmailMCPError as exc:
        return None,f"Sent header search unavailable: {exc}"
    items=search.get("items") if isinstance(search,dict) else None
    if (not search.get("ok") or search.get("status")!="history_search"
            or search.get("truncated") or int(search.get("total_matches") or 0)!=1
            or not isinstance(items,list) or len(items)!=1):
        return None,"Sent folder does not contain exactly one confirmed Message-ID match"
    item=items[0]
    uid=str(item.get("uid") or "").strip()
    if (item.get("folder")!="Sent" or str(item.get("message_id") or "").strip()!=message_id
            or not uid.isdigit()):
        return None,"Sent match folder, UID or Message-ID failed exact verification"
    if expected_sender not in _address_set(item.get("from")):
        return None,"Sent match sender does not equal the configured Alex mailbox"
    actual_to=_address_set(item.get("to"))
    actual_cc=_address_set(item.get("cc"))
    if not expected_to.issubset(actual_to):
        return None,"Sent match recipient does not equal the CRM recipient snapshot"
    if not expected_cc.issubset(actual_cc):
        return None,"Sent match CC does not equal the CRM CC snapshot"
    if str(item.get("subject") or "")!=str(row.get("subject") or ""):
        return None,"Sent match subject differs from the CRM approved snapshot"
    expected_parent=str(row.get("in_reply_to") or "").strip()
    if expected_parent and str(item.get("in_reply_to") or "").strip()!=expected_parent:
        return None,"Sent match In-Reply-To differs from the CRM approved snapshot"
    actual_refs=str(item.get("references") or "")
    if any(str(ref).strip() not in actual_refs for ref in references):
        return None,"Sent match References differs from the CRM approved snapshot"
    return {
        "folder":"Sent","uid":uid,"matches":1,"message_id":message_id,
        "from":list(item.get("from") or []),"to":list(item.get("to") or []),
        "cc":list(item.get("cc") or []),"subject":str(item.get("subject") or ""),
        "in_reply_to":str(item.get("in_reply_to") or ""),
        "references":actual_refs,
    },None


def _defer_archive_reconciliation(conn,email_id:str) -> None:
    # Reuse updated_at as a bounded polling cursor: the remote bridge retries
    # Sent-only APPEND independently; CRM checks the durable receipt at most
    # once every five minutes and never calls SMTP.
    conn.execute(
        """UPDATE email_outbox SET updated_at=?
           WHERE id=? AND status='sent_archive_failed'""",
        (now_str(),email_id),
    )



def _job_for_original_mailbox(conn, row, reference: str) -> dict[str, Any]:
    """Never check another person's durable queue for an existing email.

    Historical Alex messages keep the unmodified legacy bridge. A new account
    always uses its frozen account id, including retries/unknown sends and
    lookups during suspension. No reverse fallback if that bridge is down.
    """
    data = dict(row)
    account_id = data.get("mailbox_account_id")
    owner = data.get("sales_owner_user_id")
    transport_account = data.get("transport_job_account_id")
    if account_id:
        if not owner or (transport_account and transport_account != account_id):
            raise MULTI_MAIL.MailboxIdentityError(
                "Mail job sender account/owner mismatch; reconciliation stopped"
            )
        mailbox=MULTI_MAIL.bound_mailbox(conn,owner,account_id,for_reconcile=True)
        if mailbox["address_normalized"]=="iris@lanjingchemical.com":
            # 4193 legacy /email/jobs is intentionally unsigned and disabled.
            # Personal receipts must use exactly this email's immutable CRM
            # external_id, even if the remote internal msgid differs.
            if reference!=data["id"]:
                return {"ok":False,"status":"not_found"}
            try:
                receipt=PERSONAL_RECEIPT.read(conn,owner,reference)
            except PERSONAL_RECEIPT.PrivateJobReadError as exc:
                raise MULTI_MAIL.MailboxIdentityError(
                    "Signed Iris receipt unavailable; retry only the read") from exc
            if not receipt["found"]:
                return {"ok":False,"status":"not_found"}
            return receipt["job"]
        return MULTI_MAIL.EmailAccountTransport().request(
            conn, owner, account_id, "GET", "/email/jobs/" + reference,
            allow_statuses={"not_found", "failed"},
        )
    # Never fall back to Alex for a new employee whose sender binding is absent.
    if owner not in {None, SALES_ID.ALEX_ID}:
        raise MULTI_MAIL.MailboxIdentityError(
            "Non-Alex email has no frozen mailbox account; no legacy fallback"
        )
    return EMC.job(reference)


def sync_one(email_id: str) -> dict[str, Any]:
    # Serialize manual + background result application inside one CRM process.
    with _sync_lock:
        conn = get_conn()
        try:
            row = conn.execute(
                """SELECT id,email_mcp_msgid,status,mailbox_account_id,sales_owner_user_id,
                          transport_job_account_id,smtp_message_id,to_addr,cc,subject,
                          in_reply_to,references_json,updated_at
                   FROM email_outbox WHERE id=?""",
                (email_id,),
            ).fetchone()
            if not row:
                raise KeyError(email_id)
            # M6-49: the legacy Alex worker's automatic scan is scoped since
            # M6-48, but manual sync_one(id) was still a second writer for
            # Iris. Never apply status changes to an employee email through
            # the Alex result-service, even if explicitly called by an old
            # route or recovery handler. The signed 4193 GET remains useful
            # for diagnostics; only the future personal intent owner may
            # persist that receipt after atomic local reconciliation.
            if row["mailbox_account_id"] and row["sales_owner_user_id"]:
                try:
                    bound=MULTI_MAIL.bound_mailbox(
                        conn,row["sales_owner_user_id"],row["mailbox_account_id"],
                        for_reconcile=True)
                    is_iris=bound["address_normalized"]=="iris@lanjingchemical.com"
                except MULTI_MAIL.MailboxIdentityError:
                    is_iris=True  # Unknown personal binding cannot fall back to Alex.
                unified=UNIFIED_TRANSPORT.selected(
                    conn,row['sales_owner_user_id'],email_id)
                if is_iris or unified:
                    try:
                        receipt=(UNIFIED_TRANSPORT.receipt(
                            conn,row['sales_owner_user_id'],email_id)
                            if unified else PERSONAL_RECEIPT.read(
                            conn,row["sales_owner_user_id"],email_id))
                        evidence_state="not_found"
                        if receipt["found"]:
                            try:
                                PERSONAL_RESULT_GATE.verified_personal_result(
                                    dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                                      (email_id,)).fetchone()),receipt)
                                evidence_state="verified"
                            except PERSONAL_RESULT_GATE.PersonalResultError:
                                evidence_state="rejected"
                        # 4193 has already taken a one-use physical claim.
                        # A signed terminal UNKNOWN must leave the active
                        # scheduled queue regardless of the separate Sent
                        # business-event writer release; no send or retry.
                        if (unified and evidence_state=="verified" and
                                receipt.get('job',{}).get('status')=='delivery_unconfirmed'):
                            try:
                                applied=PERSONAL_TERMINAL.apply_unknown(
                                    conn,email_id,receipt,
                                    owner_user_id=row['sales_owner_user_id'],
                                    mailbox_account_id=row['mailbox_account_id'])
                                conn.commit()
                                return {'ok':True,'id':email_id,
                                        'personal_evidence_state':'verified',**applied}
                            except (PERSONAL_TERMINAL.TerminalReconcileRefused,
                                    sqlite3.Error):
                                return {'ok':False,'id':email_id,
                                        'changed':False,'read_only':True,
                                        'status':row['status'],
                                        'requires_personal_reconciliation':True,
                                        'safe_to_auto_retry':False,
                                        'error':'4193 terminal unknown reconciliation rejected'}
                        if (evidence_state=="verified" and
                                PERSONAL_RESULT_APPLY.enabled()):
                            try:
                                applied=PERSONAL_RESULT_APPLY.apply(
                                    conn,email_id,receipt,
                                    owner_user_id=row["sales_owner_user_id"],
                                    mailbox_account_id=row["mailbox_account_id"],
                                    sent_verifier=PERSONAL_SENT_VERIFIER.verify)
                                conn.commit()
                                return {"ok":True,"id":email_id,
                                        "personal_evidence_state":"verified",
                                        **applied}
                            except (PERSONAL_RESULT_APPLY.PersonalApplyError,
                                    ValueError) as exc:
                                return {"ok":False,"id":email_id,
                                        "changed":False,"read_only":True,
                                        "status":row["status"],
                                        "safe_to_auto_retry":False,
                                        "error":"Personal result application rejected"}
                        return {"ok":True,"id":email_id,"found":receipt["found"],
                                "changed":False,"read_only":True,
                                "personal_evidence_state":evidence_state,
                                "requires_personal_reconciliation":receipt["found"],
                                "status":row["status"],
                                "safe_to_auto_retry":False}
                    except (PERSONAL_RECEIPT.PrivateJobReadError,
                            UNIFIED_TRANSPORT.Step4TransportDenied) as exc:
                        return {"ok":False,"id":email_id,"changed":False,
                                "read_only":True,"status":row["status"],
                                "requires_personal_reconciliation":True,
                                "safe_to_auto_retry":False,
                                "error":"4193 当前员工邮箱的签名队列回执暂不可核实；未改变发送状态"}
            try:
                result = _job_for_original_mailbox(conn, row, email_id)
                if result.get("status") == "not_found" and row["email_mcp_msgid"]:
                    result = _job_for_original_mailbox(conn, row, row["email_mcp_msgid"])
            except (EMC.EmailMCPError, MULTI_MAIL.MailboxIdentityError) as e:
                # Query failure does not prove delivery failed. Preserve CRM state and never retry SMTP here.
                if row["status"]=="sent_archive_failed":
                    _defer_archive_reconciliation(conn,email_id)
                    conn.commit()
                    return {"ok":False,"id":email_id,"status":row["status"],
                            "archive_repair_pending":True,"safe_to_auto_retry":False,
                            "error":str(e)}
                return {"ok": False, "id": email_id, "status": row["status"], "error": str(e)}
            if result.get("status") == "not_found":
                if row["status"]=="sent_archive_failed":
                    _defer_archive_reconciliation(conn,email_id)
                    conn.commit()
                return {
                    "ok": True, "found": False, "changed": False,
                    "id": email_id, "status": row["status"],
                    "external_id": email_id,
                    **({"archive_repair_pending":True,"safe_to_auto_retry":False}
                       if row["status"]=="sent_archive_failed" else {}),
                }
            try:
                if row["status"]=="sent_archive_failed":
                    if row["mailbox_account_id"]:
                        _defer_archive_reconciliation(conn,email_id)
                        conn.commit()
                        return {"ok":False,"id":email_id,"status":row["status"],
                                "changed":False,"archive_repair_pending":True,
                                "error":"Account-bound archive repair requires its own mailbox history verifier",
                                "safe_to_auto_retry":False}
                    if (result.get("status")=="sent"
                            and result.get("smtp_status")=="sent"
                            and result.get("archive_status")=="archived"):
                        verification,verification_error=_verify_sent_archive(
                            conn,dict(row),result)
                        if not verification:
                            _defer_archive_reconciliation(conn,email_id)
                            conn.commit()
                            return {"ok":True,"id":email_id,"status":"sent_archive_failed",
                                    "changed":False,"archive_repair_pending":True,
                                    "archive_verification_error":verification_error,
                                    "safe_to_auto_retry":False}
                        result["archive_verification"]=verification
                        applied=ERS.apply_archive_recovery_result(conn,email_id,result)
                    else:
                        _defer_archive_reconciliation(conn,email_id)
                        conn.commit()
                        return {"ok":True,"id":email_id,"status":"sent_archive_failed",
                                "changed":False,"archive_repair_pending":True,
                                "remote_status":result.get("status"),
                                "remote_archive_status":result.get("archive_status"),
                                "remote_archive_retry_count":result.get("archive_retry_count"),
                                "safe_to_auto_retry":False}
                else:
                    applied = ERS.apply_email_result(conn, email_id, result)
            except ValueError as e:
                msg = f"external_id/request_hash 核对失败：{e}"
                conn.execute(
                    "UPDATE email_outbox SET error=?, needs_attention=1, updated_at=? WHERE id=?",
                    (msg, now_str(), email_id),
                )
                conn.commit()
                return {"ok": False, "id": email_id, "status": row["status"], "error": msg}
            conn.commit()
            return {"ok": True, "id": email_id, "mcp_result": result, **applied}
        finally:
            conn.close()


def sync_all() -> dict[str, Any]:
    # The fast transport reconciler and the unified orchestrator may run in
    # the same CRM process. Never have two whole batches apply the same
    # terminal SMTP result concurrently (business event/task side effects).
    if not _batch_lock.acquire(blocking=False):
        return {
            "ok": True, "checked": 0, "changed": 0, "results": [],
            "already_running": True, "at": now_str(),
        }
    try:
        return _sync_all_unlocked()
    finally:
        _batch_lock.release()


def _sync_all_unlocked() -> dict[str, Any]:
    conn = get_conn()
    try:
        # Preserve the historical Alex-only path for legacy mail. After
        # unified cutover, also scan owner-bound 4193 jobs; sync_one still
        # requires each employee's signed, immutable personal receipt.
        archive_cutoff=(datetime.now(ZoneInfo("Asia/Shanghai"))-timedelta(minutes=5)).strftime(
            "%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            """SELECT id FROM email_outbox
               WHERE (
                   status IN ('scheduled','sending')
                   OR (status='sent_archive_failed' AND mailbox_account_id IS NULL
                       AND COALESCE(updated_at,sent_at,created_at,'')<=?)
               )
                 AND (sales_owner_user_id IS NULL OR sales_owner_user_id=?
                      OR (?=1 AND transport_job_account_id=mailbox_account_id
                          AND EXISTS (SELECT 1 FROM mailbox_transport_profiles p
                            WHERE p.mailbox_account_id=email_outbox.mailbox_account_id
                              AND p.transport_key='http://127.0.0.1:4193')))
               ORDER BY updated_at, id""",
            (archive_cutoff,SALES_ID.ALEX_ID,int(
                os.environ.get(UNIFIED_TRANSPORT.ENABLED)=='1' and
                os.environ.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')=='1'))
        ).fetchall()
        ids = [r["id"] for r in rows]
    finally:
        conn.close()

    results = []
    for email_id in ids:
        try:
            results.append(sync_one(email_id))
        except Exception as e:
            results.append({"ok": False, "id": email_id, "error": str(e)})
    return {
        "ok": all(x.get("ok") for x in results) if results else True,
        "checked": len(results),
        "changed": sum(1 for x in results if x.get("changed")),
        "results": results,
        "at": now_str(),
    }


def _loop() -> None:
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        try:
            DRAIN.run("crm",sync_all)
        except Exception as e:
            print("[email-result-sync]", e)


def start() -> None:
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-email-result-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
