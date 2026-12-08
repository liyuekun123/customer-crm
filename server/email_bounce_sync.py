"""Background/manual synchronization of permanent IMAP bounces into CRM.

Enabled by default: production bounce handling must not depend on a manual scan.
Set EMAIL_BOUNCE_SYNC_ENABLED=0 only for maintenance/tests that must not read IMAP.
"""
from __future__ import annotations

import os
import threading
from typing import Any

from db import get_conn, now_str
import email_bounce_service as EBS
import email_mcp_client as EMC
import notification_service as NS
import email_imap_batch as BATCH
import multi_sales_legacy_imap_cutover_m713 as CUTOVER


_FOLDER = os.environ.get("EMAIL_BOUNCE_FOLDER", "INBOX").strip() or "INBOX"
_INTERVAL = max(15.0, float(os.environ.get("EMAIL_BOUNCE_SYNC_INTERVAL", "60")))
_ENABLED = os.environ.get("EMAIL_BOUNCE_SYNC_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
_LIMIT = max(1, min(int(os.environ.get("EMAIL_BOUNCE_SYNC_LIMIT", "20")), 100))
_BOOTSTRAP_LOOKBACK = max(1, min(int(os.environ.get("EMAIL_BOUNCE_BOOTSTRAP_LOOKBACK", "20")), 100))
_POISON_THRESHOLD = max(2, min(10, int(os.environ.get("EMAIL_BOUNCE_POISON_THRESHOLD", "3"))))
_POISON_FAIL_COUNTS: dict[tuple[str, str, int], int] = {}
_MAILBOX_SCOPE_ID = os.environ.get("CRM_MAILBOX_ID", "").strip().lower()
_SCOPE = f"bounces:{_FOLDER}" + (":" + _MAILBOX_SCOPE_ID if _MAILBOX_SCOPE_ID else "")
_stop = threading.Event()
_thread: threading.Thread | None = None
_sync_lock = threading.Lock()


_ERROR_NOTICE_KEY = f"email-bounce-sync-error:{_FOLDER}"

_RETRY_LIMIT = max(
    1, min(int(os.environ.get("EMAIL_BOUNCE_UNPARSED_RETRY_LIMIT", "10")), 100)
)


def retry_due_once(
    *, now: str | None = None, limit: int | None = None,
) -> dict[str, Any]:
    """Retry due unparsed-bounce evidence without applying business effects.

    A successful re-parse is stored as resolved_parsed only. It deliberately
    does not call ingest_bounce(), so this phase cannot disable contacts or
    mutate customer state.
    """
    if CUTOVER.legacy_scanner_frozen(get_conn):
        return {"blocked":"signed_account_inbound_cutover","due":0,
                "attempted":0,"resolved_parsed":0,"rescheduled":0,
                "exhausted":0,"errors":[]}
    current = str(now or now_str())[:19]
    conn = get_conn()
    try:
        due = EBS.due_unparsed_retries(
            conn, now=current, limit=limit or _RETRY_LIMIT
        )
    finally:
        conn.close()

    summary = {
        "due": len(due),
        "attempted": 0,
        "resolved_parsed": 0,
        "rescheduled": 0,
        "exhausted": 0,
        "errors": [],
    }
    for retry in due:
        summary["attempted"] += 1
        uid_raw = str(retry.get("imap_uid") or "")
        folder = str(retry.get("imap_folder") or "INBOX")
        stored_validity = str(retry.get("imap_uidvalidity") or "")
        if not uid_raw.isdigit():
            conn = get_conn()
            try:
                updated = EBS.record_unparsed_retry_failure(
                    conn, retry["id"], "invalid_stored_imap_uid",
                    now=current, terminal=True,
                )
                conn.commit()
            finally:
                conn.close()
            summary["exhausted"] += 1
            summary["errors"].append({
                "id": retry["id"], "error": "invalid_stored_imap_uid",
            })
            continue

        try:
            scan = EMC.bounce_scan(
                folder=folder,
                after_uid=max(0, int(uid_raw) - 1),
                limit=1,
            )
        except EMC.EmailMCPError as exc:
            conn = get_conn()
            try:
                updated = EBS.record_unparsed_retry_failure(
                    conn, retry["id"], str(exc), now=current,
                )
                conn.commit()
            finally:
                conn.close()
            if updated.get("state") == "exhausted":
                summary["exhausted"] += 1
            else:
                summary["rescheduled"] += 1
            summary["errors"].append({
                "id": retry["id"], "error": str(exc),
            })
            continue

        scanned_validity = str(scan.get("uidvalidity") or "")
        if stored_validity and scanned_validity and scanned_validity != stored_validity:
            error = (
                f"imap_uidvalidity_changed:{stored_validity}->{scanned_validity}"
            )
            conn = get_conn()
            try:
                EBS.record_unparsed_retry_failure(
                    conn, retry["id"], error, now=current, terminal=True,
                )
                conn.commit()
            finally:
                conn.close()
            summary["exhausted"] += 1
            summary["errors"].append({"id": retry["id"], "error": error})
            continue

        exact = next(
            (
                dict(x) for x in (scan.get("records") or [])
                if str(x.get("uid") or "") == uid_raw
            ),
            None,
        )
        if exact and exact.get("kind") not in {"unparsed_bounce", "error"}:
            conn = get_conn()
            try:
                EBS.record_unparsed_retry_parsed(
                    conn, retry["id"], exact, now=current,
                )
                conn.commit()
            finally:
                conn.close()
            summary["resolved_parsed"] += 1
            continue

        if exact:
            error = str(
                exact.get("error")
                or (exact.get("evidence") or {}).get("transport_error")
                or f"still_unparsed:{exact.get('kind') or 'unknown'}"
            )
        else:
            error = "exact_uid_not_returned"
        conn = get_conn()
        try:
            updated = EBS.record_unparsed_retry_failure(
                conn, retry["id"], error, now=current,
            )
            conn.commit()
        finally:
            conn.close()
        if updated.get("state") == "exhausted":
            summary["exhausted"] += 1
        else:
            summary["rescheduled"] += 1
        summary["errors"].append({"id": retry["id"], "error": error})
    return summary




def finalize_ready_once(
    *, dry_run: bool = False, limit: int | None = None,
) -> dict[str, Any]:
    if CUTOVER.legacy_scanner_frozen(get_conn):
        return {"blocked":"signed_account_inbound_cutover",
                "schema_ready":False,"applied":0}
    conn = get_conn()
    try:
        result = EBS.finalize_ready_unparsed(
            conn,
            dry_run=dry_run,
            limit=limit or _RETRY_LIMIT,
        )
        if not dry_run and result.get("schema_ready"):
            conn.commit()
        return result
    finally:
        conn.close()


def _persist_sync_error(message: str) -> None:
    conn = get_conn()
    try:
        NS.upsert_notification(
            conn,
            dedupe_key=_ERROR_NOTICE_KEY,
            kind="email_bounce_sync_error",
            severity="error",
            title="退信同步失败",
            body=(
                f"自动退信处理失败：{message}。系统不会跳过失败游标；"
                "后续扫描会继续重试，请检查 Email MCP/IMAP 或退信解析。"
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _resolve_sync_error() -> None:
    conn = get_conn()
    try:
        NS.resolve_notification(conn, _ERROR_NOTICE_KEY)
        conn.commit()
    finally:
        conn.close()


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
    sync_at = now_str() if synced else state.get("last_sync_at")
    validity = state.get("uidvalidity") if uidvalidity is None else uidvalidity
    conn.execute(
        """UPDATE email_sync_state
           SET uidvalidity=?, last_uid=?, last_sync_at=?, last_error=?, updated_at=?
           WHERE scope=?""",
        (validity, uid, sync_at, last_error, now_str(), _SCOPE),
    )


def sync_once(*, limit: int | None = None) -> dict[str, Any]:
    """Scan new UIDs in order and atomically apply permanent DSNs.

    Cursor advancement happens only after a whole IMAP message was processed.
    A read/parse error stops at that UID, so evidence is retried instead of skipped.
    """
    if CUTOVER.legacy_scanner_frozen(get_conn):
        return {"ok":False,"blocked":"signed_account_inbound_cutover",
                "checked":0,"applied":0,"folder":_FOLDER}
    if os.environ.get("CRM_MULTI_USER_AUTH") == "1":
        return {"ok":False,"blocked":"multi_account_bounce_ingestion_not_activated",
                "checked":0,"applied":0,"folder":_FOLDER}
    with _sync_lock:
        retry_summary = retry_due_once(
            now=now_str(), limit=_RETRY_LIMIT,
        )
        finalization_summary = finalize_ready_once(
            dry_run=False, limit=_RETRY_LIMIT,
        )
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
                # First activation must not download the entire historical mailbox. Start
                # from a bounded recent window, then the durable cursor takes over.
                bootstrap = EMC.imap_bootstrap(
                    folder=_FOLDER, lookback=_BOOTSTRAP_LOOKBACK,
                )
                current_validity = str(bootstrap.get("uidvalidity") or "")
                after_uid = int(bootstrap.get("after_uid") or 0)
            else:
                bootstrap = None
                current_validity = stored_validity

            scan = EMC.bounce_scan(
                folder=_FOLDER, after_uid=after_uid, limit=limit or _LIMIT,
            )
            scanned_validity = str(scan.get("uidvalidity") or current_validity)
            if current_validity and scanned_validity and scanned_validity != current_validity:
                # UID numbers are only stable inside one UIDVALIDITY generation. Rebase on
                # a bounded recent window in the new generation instead of timing out on
                # the entire historical mailbox.
                bootstrap = EMC.imap_bootstrap(
                    folder=_FOLDER, lookback=_BOOTSTRAP_LOOKBACK,
                )
                current_validity = str(bootstrap.get("uidvalidity") or scanned_validity)
                after_uid = int(bootstrap.get("after_uid") or 0)
                scan = EMC.bounce_scan(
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
            _persist_sync_error(str(e))
            return {
                "ok": False, "folder": _FOLDER, "after_uid": after_uid,
                "error": str(e), "checked": 0, "applied": 0,
                "unparsed_retries": retry_summary,
                "unparsed_finalization": finalization_summary,
            }

        summary = {
            "ok": True, "folder": _FOLDER, "after_uid": after_uid,
            "uidvalidity": current_validity,
            "checked": 0, "bounce_messages": 0, "bounce_recipients": 0,
            "permanent_bounce_recipients": 0, "temporary_bounce_recipients": 0,
            "unconfirmed_bounce_recipients": 0,
            "unparsed_bounce_messages": 0, "needs_review": 0,
            "applied": 0, "contact_only": 0, "duplicates": 0,
            "unmatched": 0, "ambiguous": 0, "ignored": 0,
            "last_uid": after_uid, "stopped_on_error": False,
            "poison_uids_quarantined": [],
            "unparsed_retries": retry_summary,
            "unparsed_finalization": finalization_summary,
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
                if record.get("kind") == "bounce":
                    summary["bounce_messages"] += 1
                    for item in record.get("bounces") or []:
                        evidence = dict(item)
                        evidence.setdefault("folder", _FOLDER)
                        evidence.setdefault("imap_uidvalidity", current_validity)
                        evidence.setdefault("uid", uid_raw)
                        applied = EBS.ingest_bounce(conn, evidence)
                        summary["bounce_recipients"] += 1
                        permanence = applied.get("permanence_classification")
                        if applied.get("permanent"):
                            summary["permanent_bounce_recipients"] += 1
                        elif permanence == "temporary":
                            summary["temporary_bounce_recipients"] += 1
                        else:
                            summary["unconfirmed_bounce_recipients"] += 1
                        if applied.get("duplicate"):
                            summary["duplicates"] += 1
                        else:
                            status = applied.get("match_status") or "unmatched"
                            summary[status] = summary.get(status, 0) + 1
                elif record.get("kind") == "unparsed_bounce":
                    summary["unparsed_bounce_messages"] += 1
                    evidence = dict(record.get("evidence") or {})
                    evidence.setdefault("folder", _FOLDER)
                    evidence.setdefault("imap_uidvalidity", current_validity)
                    evidence.setdefault("uid", uid_raw)
                    evidence["transport_error"] = record.get("error")
                    applied = EBS.ingest_unparsed_bounce(conn, evidence)
                    status = applied.get("match_status") or "unmatched"
                    summary[status] = summary.get(status, 0) + 1
                else:
                    # Step 6 intentionally discards ordinary inbound mail content.
                    summary["ignored"] += 1

                _set_state(conn, last_uid=uid, uidvalidity=current_validity,
                           last_error=None, synced=True)
                conn.commit()
                _POISON_FAIL_COUNTS.pop((_FOLDER, str(current_validity or ""), uid), None)
                summary["last_uid"] = uid
            except Exception as e:
                conn.rollback()
                pkey = (_FOLDER, str(current_validity or ""), uid)
                fail_cnt = int(_POISON_FAIL_COUNTS.get(pkey) or 0) + 1
                _POISON_FAIL_COUNTS[pkey] = fail_cnt
                err_brief = f"{type(e).__name__}: {str(e)[:240]}"
                if fail_cnt >= _POISON_THRESHOLD:
                    # Quarantine poison UID after repeated identical failures so 1 malformed
                    # bounce cannot fail-close the entire CRM orchestrator indefinitely.
                    try:
                        NS.upsert_notification(
                            conn,
                            dedupe_key=f"email-bounce-poison:{_FOLDER}:{current_validity}:{uid}",
                            kind="email_bounce_poison_pill",
                            severity="error",
                            title=f"退信同步已隔离异常邮件 UID {uid}",
                            body=(
                                f"文件夹 {_FOLDER} (uidvalidity={current_validity}) 邮件 UID {uid} "
                                f"连续 {fail_cnt} 次解析/入库失败（{err_brief}）。"
                                "系统已自动跳过并隔离该异常 UID 以防整条编排链路停摆，未修改任何联系人退信状态，请尽快排查修复。"
                            ),
                        )
                        _set_state(
                            conn,
                            last_uid=uid,
                            uidvalidity=current_validity,
                            last_error=f"quarantined_poison_uid:{uid}:{err_brief[:160]}",
                            synced=True,
                        )
                        conn.commit()
                        _POISON_FAIL_COUNTS.pop(pkey, None)
                        summary["last_uid"] = uid
                        summary["poison_uids_quarantined"].append(
                            {"uid": uid, "attempts": fail_cnt, "error": err_brief}
                        )
                        continue
                    except Exception:
                        conn.rollback()
                summary["stopped_on_error"] = True
                summary["error"] = f"UID {uid}: {e}"
                break
            finally:
                conn.close()

        if summary["stopped_on_error"]:
            conn = get_conn()
            try:
                _set_state(conn, last_uid=summary["last_uid"], uidvalidity=current_validity,
                           last_error=summary.get("error"), synced=True)
                conn.commit()
            finally:
                conn.close()
            summary["ok"] = False
            _persist_sync_error(str(summary.get("error") or "unknown bounce sync error"))
        elif not records:
            conn = get_conn()
            try:
                _set_state(
                    conn, last_uid=after_uid, uidvalidity=current_validity,
                    last_error=None, synced=True,
                )
                conn.commit()
                summary["last_uid"] = after_uid
            finally:
                conn.close()

        if summary.get("ok"):
            _resolve_sync_error()
        summary["at"] = now_str()
        return summary


def status(*, recent_limit: int = 30) -> dict[str, Any]:
    conn = get_conn()
    try:
        state = _ensure_state(conn)
        conn.commit()
        counts = {
            r["match_status"]: r["n"]
            for r in conn.execute(
                "SELECT match_status, COUNT(*) n FROM email_bounces GROUP BY match_status"
            )
        }
        unparsed_counts = {
            r["state"]: r["n"]
            for r in conn.execute(
                "SELECT state,COUNT(*) n FROM email_bounce_unparsed GROUP BY state"
            )
        }
        unparsed_recent = [
            dict(r) for r in conn.execute(
                """SELECT u.*,c.name customer_name
                   FROM email_bounce_unparsed u
                   LEFT JOIN customers c ON c.id=u.customer_id
                   ORDER BY u.updated_at DESC,u.id DESC
                   LIMIT ?""",
                (max(1, min(int(recent_limit), 100)),),
            )
        ]
        recent = [
            dict(r) for r in conn.execute(
                """SELECT b.*, c.name customer_name, ct.name contact_name,
                          fb.name fallback_name, fb.email fallback_email
                   FROM email_bounces b
                   LEFT JOIN customers c ON c.id=b.customer_id
                   LEFT JOIN contacts ct ON ct.id=b.contact_id
                   LEFT JOIN contacts fb ON fb.id=b.fallback_contact_id
                   ORDER BY COALESCE(b.bounced_at,b.created_at) DESC, b.id DESC
                   LIMIT ?""",
                (max(1, min(int(recent_limit), 100)),),
            )
        ]
        return {
            "ok": True, "enabled": _ENABLED, "folder": _FOLDER,
            "interval_seconds": _INTERVAL, "limit": _LIMIT,
            "bootstrap_lookback": _BOOTSTRAP_LOOKBACK,
            "state": state, "counts": counts, "recent": recent,
            "unparsed_retry_rule_version": EBS.UNPARSED_RETRY_RULE_VERSION,
            "unparsed_retry_delays_seconds": list(
                EBS.UNPARSED_RETRY_DELAYS_SECONDS
            ),
            "unparsed_final_rule_version": EBS.UNPARSED_FINAL_RULE_VERSION,
            "unparsed_finalization_schema_ready": (
                EBS.unparsed_finalization_schema_ready(conn)
            ),
            "unparsed_counts": unparsed_counts,
            "unparsed_recent": unparsed_recent,
        }
    finally:
        conn.close()


def _loop() -> None:
    import release_drain as DRAIN
    while not _stop.wait(_INTERVAL):
        try:
            DRAIN.run("crm",sync_once)
        except Exception as e:
            print("[email-bounce-sync]", e)
            try:
                _persist_sync_error(f"worker exception: {e}")
            except Exception as notice_error:
                print("[email-bounce-sync-notify]", notice_error)


def start() -> None:
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-email-bounce-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
