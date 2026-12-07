"""Recompute a stale AQ-04 first-touch schedule with one explicit user click.

Only adjusts not-yet-dispatched Lanjing drafts. The existing approved hash
cannot be retained after a time change; the user must approve again.
"""
from __future__ import annotations
import datetime as dt
import json
from zoneinfo import ZoneInfo
import aq04e_local_send_plan as PLAN
import email_local_hours_policy as LOCAL_HOURS
import company_runtime_scope as CRS
import luoke_business_context as LBC
import email_outbox_service as EOS
import services as SV
from db import now_str

ZONE_BJ=ZoneInfo("Asia/Shanghai")


def refresh(conn,email_id,expected_hash,durable_status,ref=None):
    if CRS.active_company()!="LANJING" or LBC.PUBLIC_BRAND!="lanjing":
        raise ValueError("仅澜晶工作区可重新计算首次开发邮件时间")
    r=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    if not r:raise ValueError("邮件不存在")
    row=dict(r)
    meta=json.loads(row.get("ai_metadata_json") or "{}")
    if not LOCAL_HOURS.is_development(row):
        raise ValueError("真实客户回复不属于首次开发定时规则；本入口仅调整新线程开发邮件")
    if row["status"] not in ("draft","awaiting_approval","approved"):
        raise ValueError("邮件已进入外发流程，不能刷新发送计划")
    if any(row.get(x) for x in ("sent_at","scheduled_at","email_mcp_msgid","smtp_message_id","crm_event_id")):
        raise ValueError("已有调度/发送记录，拒绝重新排期")
    if durable_status!="not_found":
        raise ValueError("Email MCP 可能存在持久任务，不能在 CRM 静默改变计划")
    digest=EOS.compute_content_hash(row)
    if expected_hash !=digest or row.get("content_hash")!=digest:
        raise ValueError("邮件内容或审核版本已改变，请刷新页面")
    when=row.get("send_at_beijing")
    now=ref or dt.datetime.now(ZONE_BJ)
    if now.tzinfo is None:now=now.replace(tzinfo=ZONE_BJ)
    if when:
        planned=dt.datetime.fromisoformat(str(when).replace("T"," ")).replace(tzinfo=ZONE_BJ)
        if planned>now:
            # A valid future business-hours plan should remain unchanged.
            policy_errors=LOCAL_HOURS.plan_errors(conn,row,"approve",ref=now)
            if not policy_errors:
                raise ValueError("当前计划仍处于有效的客户工作时间，无需重新计算")
    customer=conn.execute("SELECT id,country,tz,owner_user_id FROM customers WHERE id=?",(row["customer_id"],)).fetchone()
    if not customer:raise ValueError("缺少客户所在地")
    SV.lock_mailbox_schedule(
        conn,
        mailbox_account_id=row.get("mailbox_account_id"),
        owner_user_id=row.get("sales_owner_user_id") or customer["owner_user_id"],
    )
    plan=LOCAL_HOURS.next_plan(
        dict(customer), ref=now, conn=conn, to_addr=row.get("to_addr"),
        mailbox_account_id=row.get("mailbox_account_id"),
        owner_user_id=row.get("sales_owner_user_id") or customer["owner_user_id"],
        exclude_email_id=email_id,
        defer_on_collision_error=False,
    )
    new_time=plan["send_at_beijing"]
    if new_time==when:
        raise ValueError("新时间与旧时间相同，未修改")
    revised=dict(row,send_at_beijing=new_time)
    new_hash=EOS.compute_content_hash(revised)
    meta.update({"local_send_policy":LOCAL_HOURS.POLICY,
                 "planned_client_local":plan["send_local"],
                 "local_timezone":plan["tz"],
                 "local_send_reason":plan["reason"],
                 "tz_inferred":bool(plan.get("inferred_tz")),
                 "tz_source":plan.get("tz_source") or "customer_field",
                 "schedule_fallback_default":plan.get("tz_source")=="fallback_default_europe_berlin",
                 "dispatch_authorized":False,
                 "requires_human_reapproval_due_to_time_change":row["status"]=="approved"})
    meta.pop("send_schedule_pending_timezone",None)
    meta.pop("send_schedule_note",None)
    meta.pop("owner_manual_send_time",None)
    meta.pop("schedule_collision_retry_needed",None)
    meta.pop("schedule_collision_error",None)
    result=conn.execute(
        """UPDATE email_outbox SET send_at_beijing=?,content_hash=?,ai_metadata_json=?,
               status='awaiting_approval',approval_status='awaiting_approval',
               approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,updated_at=?
           WHERE id=? AND status=? AND content_hash=? AND COALESCE(send_at_beijing,'')=?""",
        (new_time,new_hash,json.dumps(meta,ensure_ascii=False),now_str(),
         email_id,row["status"],row["content_hash"],when or ""))
    if result.rowcount!=1:raise ValueError("邮件被并发修改，请刷新")
    SV.log_change(conn,"email_outbox",email_id,"send_at_beijing",when,new_time,
                  reason="用户点击更新最早当地工作时间；仅重置草稿待批准，不提交发信排期",actor="web")
    if row["status"]=="approved":
        SV.log_change(conn,"email_outbox",email_id,"approval_status","approved","awaiting_approval",
                      reason="发送时间改变，旧批准版本失效",actor="system")
    return {"updated":True,"id":email_id,"send_at_beijing":new_time,
            "send_local":plan["send_local"],"tz":plan["tz"],
            "status":"awaiting_approval","sent":False,"scheduled":False,
            "requires_reapproval":True}


def recover_collision_retry_drafts(
    conn,
    *,
    limit: int = 20,
    ref=None,
    timeout_ms: int = 5000,
    commit_each: bool = True,
) -> dict:
    """Automatic recovery loop for drafts deferred with `schedule_collision_retry_needed`.

    - Runs inside the existing `resolve_stale_drafts` worker step (no extra scheduler).
    - Uses each draft's own frozen `mailbox_account_id` / `sales_owner_user_id` (safe in
      both multi-user and single-user modes; never borrows another employee's identity).
    - Explicit transaction ownership: when `commit_each=True` (default), releases any
      implicit PG read transaction opened by the candidate SELECT and commits/rolls back
      each draft in its own atomic transaction so recoveries are ALWAYS persisted even
      under psycopg `autocommit=False`.
    - Never approves, schedules to Email MCP, or sends; drafts remain pre-send awaiting approval.
    """
    import database_access as DB_ACCESS
    cap = max(1, min(int(limit or 20), 100))
    if not DB_ACCESS.table_exists(conn, "email_outbox"):
        return {"ok": True, "checked": 0, "recovered": 0, "deferred": 0, "items": []}

    rows = conn.execute(
        """SELECT id, ai_metadata_json FROM email_outbox
           WHERE status IN ('draft','awaiting_approval')
             AND approved_at IS NULL
             AND sent_at IS NULL
             AND COALESCE(send_at_beijing,'') = ''
             AND ai_metadata_json LIKE '%schedule_collision_retry_needed%'
           ORDER BY updated_at ASC, id ASC
           LIMIT ?""",
        (cap,),
    ).fetchall()

    candidate_ids: list[str] = []
    for r in rows:
        raw_meta = r["ai_metadata_json"] if hasattr(r, "keys") else r[1]
        eid = r["id"] if hasattr(r, "keys") else r[0]
        try:
            parsed = json.loads(raw_meta or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed.get("schedule_collision_retry_needed") is True:
            candidate_ids.append(str(eid))

    # Release any implicit read-only PG transaction opened by table_exists/SELECT above
    # before starting per-draft write transactions.
    if commit_each and getattr(conn, "in_transaction", False):
        conn.rollback()

    recovered_items: list[dict] = []
    deferred_count = 0
    is_pg = DB_ACCESS.db_dialect(conn) == "postgresql"
    lock_sql = (
        "SELECT * FROM email_outbox WHERE id=? FOR UPDATE"
        if is_pg else "SELECT * FROM email_outbox WHERE id=?"
    )

    for eid in candidate_ids:
        own_tx = bool(commit_each)
        sp_name = f"sp_recover_retry_{len(recovered_items) + deferred_count}"
        if own_tx:
            if getattr(conn, "in_transaction", False):
                conn.rollback()
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute(f"SAVEPOINT {sp_name}")
        try:
            locked = conn.execute(lock_sql, (eid,)).fetchone()
            if not locked:
                if own_tx:
                    conn.rollback()
                else:
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            row = dict(locked)
            if (
                row.get("status") not in ("draft", "awaiting_approval")
                or row.get("approved_at") is not None
                or row.get("sent_at") is not None
                or str(row.get("send_at_beijing") or "").strip()
            ):
                if own_tx:
                    conn.rollback()
                else:
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            try:
                meta = json.loads(row.get("ai_metadata_json") or "{}")
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict) or not meta.get("schedule_collision_retry_needed"):
                if own_tx:
                    conn.rollback()
                else:
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            cust_row = conn.execute(
                "SELECT id, country, tz, owner_user_id FROM customers WHERE id=?",
                (row.get("customer_id"),),
            ).fetchone()
            if not cust_row:
                deferred_count += 1
                if own_tx:
                    conn.rollback()
                else:
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            cust = dict(cust_row)
            slot = SV.finalize_outbox_schedule_slot(
                conn,
                country=cust.get("country"),
                tz=cust.get("tz"),
                send_at_beijing=None,
                mailbox_account_id=row.get("mailbox_account_id"),
                owner_user_id=row.get("sales_owner_user_id") or cust.get("owner_user_id"),
                exclude_email_id=eid,
                is_reply=bool(row.get("reply_to_inbound_id")),
                is_manual=False,
                ref=ref,
                timeout_ms=timeout_ms,
            )
            if slot.get("collision_retry_needed") or not slot.get("send_at_beijing"):
                deferred_count += 1
                if own_tx:
                    conn.rollback()
                else:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            new_time = slot["send_at_beijing"]
            revised = dict(row, send_at_beijing=new_time)
            new_hash = EOS.compute_content_hash(revised)
            meta.pop("schedule_collision_retry_needed", None)
            meta.pop("schedule_collision_error", None)
            if slot.get("send_local"):
                meta["planned_client_local"] = slot["send_local"]
            if slot.get("tz"):
                meta["local_timezone"] = slot["tz"]
            meta["local_send_reason"] = "collision_retry_recovered"
            meta["collision_retry_recovered_at"] = now_str()
            upd = conn.execute(
                """UPDATE email_outbox
                   SET send_at_beijing=?, content_hash=?, ai_metadata_json=?, updated_at=?
                   WHERE id=?
                     AND status IN ('draft','awaiting_approval')
                     AND approved_at IS NULL
                     AND sent_at IS NULL
                     AND COALESCE(send_at_beijing,'') = ''""",
                (new_time, new_hash, json.dumps(meta, ensure_ascii=False), now_str(), eid),
            )
            if int(getattr(upd, "rowcount", 0) or 0) != 1:
                deferred_count += 1
                if own_tx:
                    conn.rollback()
                else:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                continue
            SV.log_change(
                conn,
                "email_outbox",
                eid,
                "send_at_beijing",
                None,
                new_time,
                reason="自动恢复排程错峰重试成功；草稿仍待人工审批",
                actor="collision_retry_recovery",
            )
            if own_tx:
                conn.commit()
            else:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            recovered_items.append({"email_id": eid, "send_at_beijing": new_time, "send_local": slot.get("send_local")})
        except Exception:
            deferred_count += 1
            if own_tx:
                try:
                    conn.rollback()
                except Exception:
                    pass
            else:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    pass

    return {
        "ok": True,
        "checked": len(candidate_ids),
        "recovered": len(recovered_items),
        "deferred": deferred_count,
        "items": recovered_items,
    }
