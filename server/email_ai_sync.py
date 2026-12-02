"""Manual/background phase-8 AI analysis queue.

Disabled by default. It only consumes matched, real inbound replies and delegates to
email_ai_service; resulting drafts remain awaiting_approval.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import nullcontext
from typing import Any

from db import get_conn, now_str
import email_ai_provider as AIP
import crm_runtime_control as RUNTIME_CONTROL
import email_ai_service as AIS
import ai_reply_clarification_service as CLARIFY
import services as SV
import company_runtime_scope as SCOPE
import email_inquiry_intake_service as INTAKE
import inbound_buyer_background_service as INBOUND_BACKGROUND
import multi_sales_identity as MULTI_ID
import multi_sales_legacy_ai_guard_m706 as INBOUND_PROOF
import multi_sales_provider_attribution_m709 as EXECUTION_SOURCE
from fastapi import HTTPException


_INTERVAL = max(30.0, float(os.environ.get("EMAIL_AI_SYNC_INTERVAL", "120")))
_ENABLED = os.environ.get("EMAIL_AI_SYNC_ENABLED", "0").strip().lower() in {"1", "true", "yes"}
_LIMIT = max(1, min(int(os.environ.get("EMAIL_AI_SYNC_LIMIT", "20")), 100))
_MAX_FAILED_ATTEMPTS = max(1, min(int(os.environ.get("EMAIL_AI_SYNC_MAX_FAILED_ATTEMPTS", "3")), 10))
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()
_last_cycle: dict[str, Any] = {}


def lanjing_inbound_authorized() -> bool:
    """Narrow user-authorized inbound lane, independent of proactive/send automation."""
    return bool(
        _ENABLED and os.environ.get('CRM_LANJING_REPLY_AI_ENABLED') == '1'
        and SCOPE.active_company() == 'LANJING'
        and SCOPE.selected_db() == SCOPE.LANJING_DB
        and os.environ.get('CRM_OUTBOUND_BRAND') == 'lanjing'
        and os.environ.get('CRM_MAILBOX_ID') == 'alex@lanjingchemical.com'
    )


def background_authorized() -> bool:
    if SCOPE.active_company() == 'LANJING':
        return lanjing_inbound_authorized()
    return RUNTIME_CONTROL.automation_enabled()


def _prove_lanjing_reply(conn,inbound_id,*,action="analyze"):
    """Just-in-time provenance before a shared background Provider call.

    The query-selected customer owner is not proof of physical mail receipt.
    Recheck original IMAP event, account owner, real To/CC and current customer
    against the same guard used by the legacy original UI. For non-Lanjing
    archived operations retain the existing background workflow unchanged.
    """
    if not (SCOPE.active_company()=="LANJING" or lanjing_inbound_authorized()):
        return None
    row=conn.execute("""SELECT c.owner_user_id FROM email_inbound i
        JOIN customers c ON c.id=i.customer_id WHERE i.id=?""",
        (inbound_id,)).fetchone()
    if not row or not row["owner_user_id"]:
        raise HTTPException(409,"缺少可核验的当前客户负责人")
    inbound=INBOUND_PROOF.authorized_inbound(
        conn,row["owner_user_id"],inbound_id)
    INBOUND_PROOF.require_no_active_reply(
        conn,inbound,row["owner_user_id"],action=action)
    return (inbound,row["owner_user_id"])


def sync_once(*, limit: int | None = None) -> dict[str, Any]:
    # A direct caller of sync_once must not bypass the stopped Lanjing
    # personal-inbound worker merely because this is not the _loop thread.
    lanjing_mode=(SCOPE.active_company()=="LANJING" or lanjing_inbound_authorized())
    if lanjing_mode and not lanjing_inbound_authorized():
        return {"ok":False,"checked":0,"analyzed":0,
                "skipped":"lanjing_reply_ai_lane_not_authorized"}
    provider = AIP.provider_status()
    if not provider.get("enabled", True) or AIP.quota_wait_state():
        return {
            "ok": True, "paused": True, "skipped": "provider_quota_wait" if AIP.quota_wait_state() else "provider_paused",
            "provider": provider, "checked": 0, "analyzed": 0,
        }
    if not provider.get("configured"):
        return {
            "ok": False, "error": "AI provider is not configured",
            "provider": provider, "checked": 0, "analyzed": 0,
        }
    with _lock:
        intake = INTAKE.sync_once(get_conn) if lanjing_inbound_authorized() else None
        inbound_background = (
            INBOUND_BACKGROUND.sync_once(get_conn,limit=2)
            if lanjing_inbound_authorized() else None
        )
        # Fast discovery filter only. Before each Provider call, recheck full
        # physical IMAP provenance, owner, and original To/CC with M706.
        # An admin's verified personal mailbox is as eligible as a sales
        # account; role alone never grants another user's mail access.
        account_scope_sql = ""
        account_scope_args = ()
        if lanjing_mode:
            account_scope_sql = """
                          AND (
                            (c.owner_user_id=? AND i.mailbox_account_id IS NULL)
                            OR (
                              c.owner_user_id IS NOT NULL
                              AND EXISTS (
                                SELECT 1
                                FROM channel_accounts ca
                                JOIN user_channel_bindings ub
                                  ON ub.account_id=ca.id
                                 AND ub.user_id=c.owner_user_id
                                 AND ub.active=1 AND ub.permission='owner'
                                JOIN crm_users u
                                  ON u.id=ub.user_id AND u.status='active'
                                 AND u.role IN ('admin','sales')
                                JOIN crm_user_preferences pref
                                  ON pref.user_id=u.id
                                 AND pref.default_email_account_id=ca.id
                                JOIN email_account_signatures sig
                                  ON sig.account_id=ca.id
                                WHERE ca.id=i.mailbox_account_id
                                  AND ca.company_id='LANJING'
                                  AND ca.channel='email'
                                  AND ca.enabled=1
                                  AND ca.verification_status='verified'
                                  AND TRIM(COALESCE(sig.signature_text,''))<>''
                                  AND TRIM(COALESCE(sig.signature_html,''))<>''
                              )
                            )
                          )
            """
            account_scope_args = (MULTI_ID.ALEX_ID,)
        conn = get_conn()
        try:
            from database_access import sql_for
            due_expr = sql_for(
                conn,
                sqlite="datetime(a.next_retry_at)<=datetime('now','localtime')",
                pg="CAST(a.next_retry_at AS timestamp)<=now() AT TIME ZONE 'Asia/Shanghai'",
            )
            rows = [
                dict(r) for r in conn.execute(
                    f"""SELECT i.id
                       FROM email_inbound i
                       JOIN customers c ON c.id=i.customer_id
                       LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
                       WHERE i.kind='reply' AND i.match_status='applied'
                         AND i.customer_id IS NOT NULL
                         AND i.ai_ignored_at IS NULL
                         AND NOT EXISTS (SELECT 1 FROM email_inquiry_intake q WHERE q.inbound_id=i.id
                             AND q.state NOT IN ('ready','needs_review','not_inquiry'))
                         AND (
                           a.id IS NULL
                           OR (
                             a.status='failed'
                             AND COALESCE(a.failure_count,0) < ?
                             AND (
                               a.next_retry_at IS NULL
                               OR {due_expr}
                             )
                           )
                         )
                         AND NOT EXISTS (
                           SELECT 1
                           FROM events newer
                           WHERE newer.customer_id=i.customer_id
                             AND newer.direction='in'
                             AND (
                               newer.event_type='客户回复'
                               OR (newer.channel='web_form' AND newer.event_type='询价')
                             )
                             AND newer.id<>i.event_id
                             AND COALESCE(newer.occurred_at_bj,'')>
                                 COALESCE(i.received_at_bj,i.created_at,'')
                         )
                       {account_scope_sql}
                       ORDER BY COALESCE(i.received_at_bj,i.created_at),i.id
                       LIMIT ?""",
                    (
                        _MAX_FAILED_ATTEMPTS,
                        *account_scope_args,
                        max(1, min(int(limit or _LIMIT), 100)),
                    ),
                )
            ]
        finally:
            conn.close()

        summary = {
            "ok": True, "provider": provider, "checked": 0, "analyzed": 0,
            "needs_review": 0, "failed": 0, "drafts_created": 0, "errors": [],
            "provenance_skipped":0,"provenance_resumes_skipped":0,
            "inquiry_intake": intake,
            "inbound_background": inbound_background,
        }
        # Resume provider after an explicit human answer, on the same bounded
        # inbound-only worker. Do not reserve a DB write lock while AI thinks.
        conn=get_conn()
        try:
            reused=CLARIFY.reconcile_repeated_reach_questions(conn)
            conn.commit()
            resumes=[dict(x) for x in conn.execute(
                f"""SELECT cl.* FROM ai_reply_clarifications cl
                   JOIN email_inbound i ON i.id=cl.inbound_id
                   JOIN customers c ON c.id=i.customer_id
                   WHERE cl.state='answered' AND cl.attempts<?
                     AND (cl.next_retry_at IS NULL OR cl.next_retry_at<=?)
                   {account_scope_sql}
                   ORDER BY cl.answered_at,cl.id LIMIT 4""",
                (CLARIFY.MAX_RESUMES,now_str(),*account_scope_args))]
        finally:
            conn.close()
        summary["resumed"]=0
        summary["prior_attestations_reused"]=reused
        summary["resumed_drafts"]=0
        summary["resume_errors"]=[]
        import release_drain as DRAIN
        for item in resumes:
            if DRAIN.holding("crm"):
                summary['skipped']='release_drain';break
            if AIP.quota_wait_state("analyze_customer_reply_v1"):
                summary['skipped']='provider_quota_wait';break
            conn=get_conn()
            try:
                original=_prove_lanjing_reply(
                    conn,item["inbound_id"],action="reanalyze")
            except (HTTPException,sqlite3.Error) as exc:
                summary["provenance_resumes_skipped"]+=1
                summary["resume_errors"].append({
                    "inbound_id":item["inbound_id"],
                    "code":getattr(exc,"status_code",409),
                    "reason":"unverified_inbound_or_active_reply"})
                conn.close()
                continue
            if not CLARIFY.claim(conn,item["id"]):
                conn.close()
                continue
            conn.commit()
            batch=CLARIFY.by_id(conn,item["id"])
            try:
                previous={r[0] for r in conn.execute(
                    "SELECT id FROM email_outbox WHERE reply_to_inbound_id=?",
                    (batch["inbound_id"],))}
                inbound=conn.execute(
                    "SELECT * FROM email_inbound WHERE id=?",
                    (batch["inbound_id"],)
                ).fetchone()
                if not inbound or CLARIFY.source_hash(dict(inbound))!=batch["source_hash"]:
                    raise ValueError("original customer message changed; clarification is stale")
                current=AIS.get_analysis(conn,batch["inbound_id"])
                note=CLARIFY.feedback_for_resume(conn,batch)
                scope=(EXECUTION_SOURCE.source(
                    actor_user_id=original[1],
                    trigger="background_clarification_worker",
                    inbound_id=batch["inbound_id"],
                    mailbox_account_id=original[0]["mailbox_account_id"])
                    if original else nullcontext())
                with scope:
                    if current and current["status"] in ("analyzed","needs_review"):
                        result=AIS.reanalyze_inbound(
                            conn,batch["inbound_id"],feedback=note,
                            actor="ai_human_resume")
                    else:
                        result=AIS.analyze_inbound(
                            conn,batch["inbound_id"],feedback=note,create_draft=True,
                            actor="ai_human_resume")
                # Never count an old/held reply as successfully resumed.
                outbox_id=(result.get("revised_draft_id") or
                           (result.get("reply_outbox_id") if result.get("created_draft") else None))
                if (result.get("status")=="analyzed" and not outbox_id
                        and not result.get("commercial_blocking")
                        and not result.get("preserved_held_draft_id")
                        and not result.get("risk_flags")):
                    generated=AIS.create_draft_from_current_analysis(
                        conn,batch["inbound_id"],actor="ai_human_resume")
                    if generated.get("created_draft"):
                        outbox_id=generated.get("reply_outbox_id")
                if result.get("status")=="needs_human":
                    # Another, different question was opened. This round is
                    # completed, not a provider failure.
                    CLARIFY.finish(conn,batch,outbox_id=None)
                else:
                    CLARIFY.finish(
                        conn,batch,outbox_id=outbox_id,
                        manual_review=not bool(outbox_id))
                if original:
                    checked=INBOUND_PROOF.authorized_inbound(
                        conn,original[1],batch["inbound_id"])
                    INBOUND_PROOF.verify_new_drafts(
                        conn,checked,original[1],previous,
                        claimed_id=outbox_id)
                conn.commit()
                summary["resumed"]+=1
                if outbox_id:summary["resumed_drafts"]+=1
            except AIP.ProviderQuotaError:
                conn.rollback()
                conn.execute("UPDATE ai_reply_clarifications SET state='answered',attempts=?,next_retry_at=?,updated_at=? WHERE id=? AND state='resuming' AND attempts=?",
                    (item["attempts"],item.get("next_retry_at"),now_str(),item["id"],batch["attempts"]))
                conn.commit()
                summary["skipped"]="provider_quota_wait"
                break
            except Exception as exc:
                conn.rollback()
                try:
                    CLARIFY.finish(
                        conn,batch,error=str(exc),
                        stale=any(token in str(exc).lower() for token in (
                            "stale","newer customer reply","original customer message changed")))
                    conn.commit()
                except Exception:
                    conn.rollback()
                summary["resume_errors"].append({
                    "inbound_id":batch["inbound_id"],
                    "error":str(exc)[:260]})
            finally:
                conn.close()
        for row in rows:
            if DRAIN.holding("crm"):
                summary['skipped']='release_drain';break
            if AIP.quota_wait_state("analyze_customer_reply_v1"):
                summary['skipped']='provider_quota_wait';break
            conn = get_conn()
            proof=None
            previous=set()
            try:
                proof=_prove_lanjing_reply(conn,row["id"])
                previous={r[0] for r in conn.execute(
                    "SELECT id FROM email_outbox WHERE reply_to_inbound_id=?",
                    (row["id"],))}
                summary["checked"] += 1
                run_id = f"email-ai-sync:{row['id']}:{now_str()}"
                with SV.audit_scope(
                    run_id=run_id,
                    evidence={
                        "worker": "email_ai_sync",
                        "inbound_id": row["id"],
                    },
                ), (EXECUTION_SOURCE.source(
                    actor_user_id=proof[1],
                    trigger="background_reply_worker",
                    inbound_id=row["id"],
                    mailbox_account_id=proof[0]["mailbox_account_id"])
                    if proof else nullcontext()):
                    result = AIS.analyze_inbound(
                        conn, row["id"], create_draft=True
                    )
                if proof:
                    fresh=INBOUND_PROOF.authorized_inbound(
                        conn,proof[1],row["id"])
                    INBOUND_PROOF.verify_new_drafts(
                        conn,fresh,proof[1],previous,
                        claimed_id=(result.get("reply_outbox_id")
                                    if result.get("created_draft") else None))
                conn.commit()
                if result.get("status") == "needs_review":
                    summary["needs_review"] += 1
                else:
                    summary["analyzed"] += 1
                if result.get("created_draft"):
                    summary["drafts_created"] += 1
            except AIP.ProviderQuotaError:
                conn.rollback();summary['skipped']='provider_quota_wait';break
            except HTTPException as exc:
                conn.rollback()
                summary["provenance_skipped"]+=1
                summary["errors"].append({
                    "inbound_id":row["id"],"status":exc.status_code,
                    "reason":"unverified_inbound_or_active_reply"})
            except Exception as e:
                if proof:
                    after={r[0] for r in conn.execute(
                        "SELECT id FROM email_outbox WHERE reply_to_inbound_id=?",
                        (row["id"],))}
                    if after!=previous:
                        conn.rollback()
                    else:
                        conn.commit()  # retain non-draft retry diagnostics
                else:
                    conn.commit()
                summary["failed"] += 1
                summary["errors"].append({"inbound_id": row["id"], "error": str(e)})
            finally:
                conn.close()
        summary["at"] = now_str()
        _last_cycle.clear()
        _last_cycle.update(summary)
        return summary


def status(*, recent_limit: int = 40) -> dict[str, Any]:
    conn = get_conn()
    try:
        counts = {
            r["status"]: r["n"]
            for r in conn.execute(
                "SELECT status,COUNT(*) n FROM email_reply_analysis GROUP BY status"
            )
        }
        from database_access import sql_for
        due_expr = sql_for(
            conn,
            sqlite="datetime(a.next_retry_at)<=datetime('now','localtime')",
            pg="CAST(a.next_retry_at AS timestamp)<=now() AT TIME ZONE 'Asia/Shanghai'",
        )
        deferred_expr = sql_for(
            conn,
            sqlite="datetime(next_retry_at)>datetime('now','localtime')",
            pg="CAST(next_retry_at AS timestamp)>now() AT TIME ZONE 'Asia/Shanghai'",
        )
        pending = [
            dict(r) for r in conn.execute(
                f"""SELECT i.id inbound_id,i.received_at_bj,i.from_name,i.from_addr,i.subject,i.body_text,
                          i.customer_id,c.name customer_name
                   FROM email_inbound i
                   JOIN customers c ON c.id=i.customer_id
                   LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
                   WHERE i.kind='reply' AND i.match_status='applied'
                     AND i.ai_ignored_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM email_inquiry_intake q WHERE q.inbound_id=i.id
                         AND q.state NOT IN ('ready','needs_review','not_inquiry'))
                     AND (
                       a.id IS NULL
                       OR (
                         a.status='failed'
                         AND COALESCE(a.failure_count,0) < ?
                         AND (
                           a.next_retry_at IS NULL
                           OR {due_expr}
                         )
                       )
                     )
                     AND NOT EXISTS (
                       SELECT 1
                       FROM events newer
                       WHERE newer.customer_id=i.customer_id
                         AND newer.direction='in'
                         AND (
                           newer.event_type='客户回复'
                           OR (newer.channel='web_form' AND newer.event_type='询价')
                         )
                         AND newer.id<>i.event_id
                         AND COALESCE(newer.occurred_at_bj,'')>
                             COALESCE(i.received_at_bj,i.created_at,'')
                     )
                   ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC,i.id DESC
                   LIMIT 40""",
                (_MAX_FAILED_ATTEMPTS,),
            )
        ]
        recent = [
            dict(r) for r in conn.execute(
                """SELECT a.*, i.from_name,i.from_addr,i.subject inbound_subject,
                          i.received_at_bj,c.name customer_name
                   FROM email_reply_analysis a
                   JOIN email_inbound i ON i.id=a.inbound_id
                   JOIN customers c ON c.id=a.customer_id
                   ORDER BY COALESCE(a.analyzed_at,a.updated_at) DESC,a.id DESC
                   LIMIT ?""",
                (max(1, min(int(recent_limit), 100)),),
            )
        ]
        for row in recent:
            for key in (
                "requested_products_json", "unsupported_products_json",
                "requested_actions_json", "questions_json", "risk_flags_json",
            ):
                try:
                    row[key[:-5]] = json.loads(row.get(key) or "[]")
                except Exception:
                    row[key[:-5]] = []
            rev = conn.execute(
                """SELECT revision_no,feedback_text,created_by,created_at
                   FROM email_reply_analysis_revision
                   WHERE analysis_id=? ORDER BY revision_no DESC LIMIT 1""",
                (row["id"],),
            ).fetchone()
            row["revision_no"] = int(rev["revision_no"] or 1) if rev else 1
            row["human_feedback"] = rev["feedback_text"] if rev else None
            row["reanalyzed_by"] = rev["created_by"] if rev else None
            row["reanalyzed_at"] = rev["created_at"] if rev else None
            row['quote_preparation_available'] = AIS.quote_preparation_available(conn, row['inbound_id'], row)
        return {
            "ok": True, "enabled": _ENABLED,
            "background_authorized": background_authorized(),
            "thread_alive": bool(_thread and _thread.is_alive()),
            "last_cycle": dict(_last_cycle),
            "inquiry_intake": INTAKE.status(conn),
            "interval_seconds": _INTERVAL, "limit": _LIMIT,
            "max_failed_attempts": _MAX_FAILED_ATTEMPTS,
            "provider": AIP.provider_status(), "counts": counts,
            "opportunity_handoff": AIS.OHS.status(),
            "pending": pending, "recent": recent,
            "retry_deferred": conn.execute(
                f"""SELECT COUNT(*) FROM email_reply_analysis
                   WHERE status='failed'
                     AND COALESCE(failure_count,0) < ?
                     AND next_retry_at IS NOT NULL
                     AND {deferred_expr}""",
                (_MAX_FAILED_ATTEMPTS,),
            ).fetchone()[0],
            "retry_exhausted": conn.execute(
                """SELECT COUNT(*) FROM email_reply_analysis
                   WHERE status='failed'
                     AND COALESCE(failure_count,0) >= ?""",
                (_MAX_FAILED_ATTEMPTS,),
            ).fetchone()[0],
            "ignored": conn.execute(
                "SELECT COUNT(*) FROM email_inbound WHERE ai_ignored_at IS NOT NULL"
            ).fetchone()[0],
        }
    finally:
        conn.close()


def worker_status() -> dict[str, Any]:
    """Safe worker readiness for employee-scoped projections; never returns mail content."""
    provider = AIP.provider_status()
    authorized = background_authorized()
    callable_provider = bool(provider.get(
        "callable", provider.get("configured") and provider.get("enabled", True)))
    cycle = dict(_last_cycle)
    return {
        "enabled": bool(_ENABLED and authorized and callable_provider),
        "configured": bool(_ENABLED),
        "authorized": bool(authorized),
        "running": bool(_thread and _thread.is_alive()),
        "interval_seconds": int(_INTERVAL),
        "provider": {
            "mode": provider.get("mode"),
            "model": provider.get("effective_model") or provider.get("model"),
            "configured": bool(provider.get("configured")),
            "enabled": bool(provider.get("enabled")),
            "paused": bool(provider.get("paused")),
            "callable": callable_provider,
        },
        "last_cycle": {
            "at": cycle.get("at"),
            "ok": cycle.get("ok"),
            "checked": int(cycle.get("checked") or 0),
            "analyzed": int(cycle.get("analyzed") or 0),
            "needs_review": int(cycle.get("needs_review") or 0),
            "failed": int(cycle.get("failed") or 0),
            "drafts_created": int(cycle.get("drafts_created") or 0),
            "has_error": bool(cycle.get("error") or cycle.get("errors")
                              or cycle.get("resume_errors")),
        },
        "scope": "shared_company_worker_with_owner_and_mailbox_gates",
    }


def _loop() -> None:
    import release_drain as DRAIN
    # Process already-answered or recoverable human questions shortly after a
    # service restart; retain the configured cadence for later ordinary runs.
    first_cycle=True
    while not _stop.wait(min(_INTERVAL,10.0) if first_cycle else _INTERVAL):
        first_cycle=False
        if not background_authorized():
            continue
        try:
            DRAIN.run("crm",sync_once)
        except Exception as e:
            _last_cycle.clear()
            _last_cycle.update({'ok': False, 'error': str(e)[:500], 'at': now_str()})
            print("[email-ai-sync]", e)


def start() -> None:
    global _thread
    if not _ENABLED or not background_authorized() or not AIP.provider_status().get("configured"):
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-email-ai-sync", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
