"""写接口：核验 / 主备收件人 / 报价 / 附件 / 合并 / 批量字段 / 备份 / 审计。

约定
----
* 每个会改数据的接口都调 `SV.log_changes` 落 `change_log`（UP-20），
  这样客户页的「变更历史」能回答「这个状态是谁什么时候改的」。
* 事件相关写入后必须调 `S.index_events` 同步 FTS 索引（UP-13），
  否则新录入的内容搜不到。
* 所有写操作都在一个事务里，失败整体回滚。
* 这一层也是 **Agent 的写入口**：创建客户走 `POST /api/customers`（幂等去重），
  批量录入走 `POST /api/customers/{cid}/events/bulk`，
  背调资料走 `PUT /api/customers/{cid}/profile`。接口说明见 `/api/guide`。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import emailcheck as EC
import email_outbox_service as EOS
import commercial_progress_projector as CPP
import inbound_reply_task_service as IRT
import queries as Q
import reply_draft_context_guard as RDG
import search as S
import services as SV
import lanjing_open_customer_guard as OPEN_GUARD
import multi_sales_identity as MULTI_SALES
import customer_profile_shared_service as PROFILE_SHARED
import customer_manual_event_m704 as MANUAL_EVENTS
import communication_record_maintenance as COMM_MAINTENANCE
import multi_sales_formal_business as BUSINESS
from db import IdGen, get_conn, now_str
from importers import common as C
from taxonomy import (CHANNELS as TAX_CHANNELS, EVENT_TYPES as TAX_EVENT_TYPES,
                      INTENTS as TAX_INTENTS, STATUSES as TAX_STATUSES,
                      STOP_DEVELOPMENT_REASONS as TAX_STOP_DEVELOPMENT_REASONS,
                      VERIFY_RESULTS as TAX_VERIFY_RESULTS)

router = APIRouter(prefix="/api", tags=["write"])

ACTOR = "web"

# 允许前端直接改的客户字段（白名单，防止越权写 status_raw / merged_into 等）
CUSTOMER_FIELDS = {
    "name", "domain", "aliases", "country", "region", "tz", "customer_type",
    "size_match", "priority", "score", "status", "group_name", "send_local_time",
    "source_primary", "notes", "profile_md", "excluded", "exclude_reason", "norm_name",
    "stop_reason", "stop_note",
}
CONTACT_FIELDS = {
    "name", "role", "role_class", "level", "email", "email_type", "phone",
    "whatsapp", "wechat", "email_status", "is_primary", "is_fallback", "is_do_not_send",
    "notes",
}
EVENT_FIELDS = {
    "channel", "direction", "event_type", "batch", "intent", "occurred_at_bj",
    "occurred_at_local", "tz", "subject", "body", "summary", "outcome",
    "related_products", "attachments", "bounce_addr", "bounce_reason", "contact_id",
}


def _row(conn, sql: str, args=()) -> Optional[dict]:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else None


def _need(conn, table: str, rid: str) -> dict:
    r = _row(conn, f"SELECT * FROM {table} WHERE id=?", (rid,))
    if not r:
        raise HTTPException(404, f"{table} {rid} not found")
    return r


def _jsonable(v: Any) -> Any:
    """change_log 存的是文本；列表/字典统一转 JSON 串。"""
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return v


def _diff(conn, entity: str, eid: str, before: dict, after: dict,
          reason: Optional[str] = None) -> int:
    return SV.log_changes(conn, entity, eid,
                          {k: _jsonable(v) for k, v in before.items()},
                          {k: _jsonable(v) for k, v in after.items()},
                          reason=reason, actor=ACTOR)


def _project_commercial_safe(conn, *, event_id: str | None = None, customer_id: str | None = None):
    conn.execute("SAVEPOINT commercial_progress_projection")
    try:
        out = None
        if event_id:
            out = CPP.project_event(conn, event_id, actor="manual_commercial_projector")
        if customer_id:
            customer_out = CPP.project_customer(conn, customer_id, actor="manual_commercial_projector")
            out = {"event": out, "customer": customer_out} if event_id else customer_out
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return out
    except Exception as exc:
        conn.execute("ROLLBACK TO SAVEPOINT commercial_progress_projection")
        conn.execute("RELEASE SAVEPOINT commercial_progress_projection")
        return {"ok": False, "error": str(exc)}


# ================================================================ 事件写入（共用）
class EventIn(BaseModel):
    """单个事件。被「记录互动」「批量录入」「创建客户时顺带记一条」共用。"""
    channel: str = "email"
    direction: str = "out"
    event_type: Optional[str] = None
    batch: Optional[str] = None
    intent: Optional[str] = None
    occurred_at_bj: Optional[str] = None
    occurred_at_local: Optional[str] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    summary: Optional[str] = None
    outcome: Optional[str] = None
    attachments: Optional[List[str]] = None
    related_products: Optional[List[str]] = None
    bounce_addr: Optional[str] = None
    bounce_reason: Optional[str] = None
    contact_id: Optional[str] = None


def _apply_reply_lifecycle(conn, cid: str, eid: str, d: EventIn) -> dict[str, Any] | None:
    if d.direction != "in" or d.event_type != "客户回复":
        return None
    status_row = conn.execute("SELECT status,first_touch_at,last_touch_at FROM customers WHERE id=?", (cid,)).fetchone()
    status_before = status_row["status"] if status_row else None
    advance = False
    try:
        advance = not status_before or TAX_STATUSES.index(status_before) < TAX_STATUSES.index("已回复")
    except ValueError:
        advance = True
    if advance:
        conn.execute("UPDATE customers SET status=?,updated_at=? WHERE id=?", ("已回复", now_str(), cid))
        SV.log_change(conn, "customers", cid, "status", status_before, "已回复",
                      reason=f"登记真实客户回复 {eid}，自动推进状态", actor=ACTOR)
    if d.occurred_at_bj and status_row:
        first = status_row["first_touch_at"] or d.occurred_at_bj
        last = max([x for x in (status_row["last_touch_at"], d.occurred_at_bj) if x])
        conn.execute("UPDATE customers SET first_touch_at=?,last_touch_at=?,updated_at=? WHERE id=?",
                     (first, last, now_str(), cid))
    invalidation = RDG.invalidate_for_new_reply(
        conn, cid, new_event_id=eid, new_reply_at_bj=d.occurred_at_bj,
    )
    stale = IRT.close_stale_no_reply_tasks(
        conn, cid, reply_event_id=eid, reply_at_bj=d.occurred_at_bj, actor=ACTOR,
    )
    review = IRT.ensure_reply_review_task(
        conn, cid, reply_event_id=eid, channel=d.channel, subject=d.subject, body=d.body,
        reply_at_bj=d.occurred_at_bj, actor=ACTOR,
    )
    return {"context_invalidation": invalidation, "closed_no_reply_tasks": stale.get("closed", []), "reply_task": review}


def _insert_event(conn, cid: str, d: EventIn) -> Optional[str]:
    """写入一条事件；幂等去重返回 None。顺带补 batch/intent 并同步 FTS。"""
    if d.channel not in TAX_CHANNELS:
        raise HTTPException(400, f"channel 需为 {'/'.join(TAX_CHANNELS)}，收到 {d.channel!r}")
    if d.direction not in ("in", "out"):
        raise HTTPException(400, "direction 需为 in（客户来）或 out（我方去）")
    if d.contact_id and not conn.execute(
            "SELECT 1 FROM contacts WHERE id=?", (d.contact_id,)).fetchone():
        raise HTTPException(400, f"contact_id {d.contact_id} 不存在")
    eid = C.add_event(
        conn, IdGen(conn, "events", "EVT"), cid,
        channel=d.channel, direction=d.direction, event_type=d.event_type,
        occurred_at_bj=d.occurred_at_bj, occurred_at_local=d.occurred_at_local,
        subject=d.subject, body=d.body, summary=d.summary,
        attachments=d.attachments, related_products=d.related_products,
        outcome=d.outcome, contact_id=d.contact_id, source="Agent/手工登记",
    )
    if not eid:
        return None                       # 幂等：source_hash 已存在
    extra = {k: getattr(d, k) for k in ("batch", "intent", "bounce_addr", "bounce_reason")
             if getattr(d, k)}
    if extra:
        conn.execute(f"UPDATE events SET {', '.join(f'{k}=?' for k in extra)} WHERE id=?",
                     list(extra.values()) + [eid])
    S.index_events(conn, [eid])
    _apply_reply_lifecycle(conn, cid, eid, d)
    _project_commercial_safe(conn, event_id=eid)
    return eid


def _touch_customer(conn, cid: str, when: Optional[str], status: Optional[str] = None):
    row = conn.execute("SELECT first_touch_at,last_touch_at FROM customers WHERE id=?",
                       (cid,)).fetchone()
    w = when or now_str()
    first = row["first_touch_at"] or w
    last = max([x for x in (row["last_touch_at"], w) if x])
    if status:
        conn.execute("UPDATE customers SET status=?,first_touch_at=?,last_touch_at=?,updated_at=?"
                     " WHERE id=?", (status, first, last, now_str(), cid))
    else:
        conn.execute("UPDATE customers SET first_touch_at=?,last_touch_at=?,updated_at=?"
                     " WHERE id=?", (first, last, now_str(), cid))


# ================================================================ 创建客户（Agent 入口）
class CustomerIn(BaseModel):
    """新建客户。带幂等去重，Agent 可以放心重复调用。"""
    name: str
    domain: Optional[str] = None
    aliases: Optional[str] = None
    country: Optional[str] = None
    region: Optional[str] = None
    tz: Optional[str] = None
    customer_type: Optional[str] = None
    size_match: Optional[str] = None
    priority: Optional[str] = None
    score: Optional[int] = None
    status: Optional[str] = None
    group_name: Optional[str] = None
    send_local_time: Optional[str] = None
    source_primary: Optional[str] = None
    notes: Optional[str] = None
    profile_md: Optional[str] = None
    excluded: Optional[int] = None
    exclude_reason: Optional[str] = None
    stop_reason: Optional[str] = None
    stop_note: Optional[str] = None
    # 命中已有客户时怎么办：return=原样返回（默认，最安全）/ update=用本请求覆盖非空字段
    # / error=返回 409 让调用方自己决定
    on_conflict: str = "return"
    contact: Optional[ContactIn] = None       # 顺带建首个联系人
    event: Optional[EventIn] = None           # 顺带记第一条互动
    reason: Optional[str] = None


@router.post("/customers")
def create_customer(payload: CustomerIn, request: Request = None):
    """创建客户（幂等）。

    ⚠️ 这是给 Agent 用的主入口。先去重再创建，避免 AI 反复录入把同一家
    客户建成好几条 —— 归并键顺序与导入器一致（SOP §0）：
    官网域名 → 公司邮箱域名 → 规范名 → 别名 → 电话。
    """
    if not (payload.name or "").strip():
        raise HTTPException(400, "name 必填")
    if payload.on_conflict not in ("return", "update", "error"):
        raise HTTPException(400, "on_conflict 需为 return / update / error")

    conn = get_conn()
    try:
        name = payload.name.strip()
        domain = C.extract_domain(payload.domain) if payload.domain else None
        em = payload.contact.email if payload.contact else None
        ph = payload.contact.phone if payload.contact else None
        found = C.find_customer(conn, name=name, domain=domain, email=em, phone=ph)

        vals = {k: getattr(payload, k) for k in CUSTOMER_FIELDS
                if k not in ("norm_name",) and getattr(payload, k) is not None}
        # 国家中英混写统一（India → 印度）
        if vals.get("country"):
            vals["country"] = C.normalize_country(vals["country"]) or vals["country"]
        # 状态必须是受控词表；给自由文本也尝试归一，但绝不静默写入无效值
        if vals.get("status"):
            st = vals["status"]
            if st not in TAX_STATUSES:
                from normalize_status import map_free_text
                st = map_free_text(st)
                if st not in TAX_STATUSES:
                    raise HTTPException(
                        400, f"status 需为受控词表之一：{TAX_STATUSES}（收到 {payload.status!r}）")
                vals["status_raw"] = payload.status
                vals["status"] = st

        _validate_stop_development_fields(
            vals, effective_status=vals.get("status"),
            require_reason=vals.get("status") == "不再开发",
        )

        # ---------------- 命中已有 ----------------
        if found:
            if payload.on_conflict == "error":
                raise HTTPException(409, f"客户已存在：{found}（{name}）；如需更新请用 on_conflict=update")
            if payload.on_conflict == "return":
                return {"ok": True, "created": False, "id": found, "matched": name,
                        "hint": "已按归并键命中现有客户，未做任何修改。要覆盖请用 on_conflict=update"}
            before = _row(conn, "SELECT * FROM customers WHERE id=?", (found,))
            # A duplicate match can only be updated by its current owner.
            # Without this check, POST /customers on_conflict=update could
            # bypass /customers/{cid}'s signed employee ownership gate.
            if os.environ.get("CRM_MULTI_USER_AUTH")=="1":
                current_actor=getattr(getattr(request,"state",None),"crm_user_id",None)
                if not current_actor or before.get("owner_user_id")!=current_actor:
                    raise HTTPException(403,"匹配到其他员工负责的客户，禁止通过重复录入更新")
            after = {k: v for k, v in vals.items() if (before.get(k) or "") != (v or "")}
            if after:
                after["updated_at"] = now_str()
                conn.execute(
                    f"UPDATE customers SET {', '.join(f'{k}=?' for k in after)} WHERE id=?",
                    list(after.values()) + [found])
                _diff(conn, "customers", found, {k: before.get(k) for k in after}, after,
                      payload.reason or "Agent 更新客户")
            eid = _insert_event(conn, found, payload.event) if payload.event else None
            if after.get("status") == "样品/报价中":
                _project_commercial_safe(conn, customer_id=found)
            conn.commit()
            return {"ok": True, "created": False, "updated": len(after), "id": found,
                    "matched": name, "event_id": eid}

        # ---------------- 新建 ----------------
        cid = IdGen(conn, "customers", "CUS").next()
        vals["norm_name"] = C.norm_name(name)
        vals["domain"] = domain
        vals["name"] = name
        vals["created_at"] = vals["updated_at"] = now_str()
        # ⚠️ id 必须显式写进去：customers.id 是 TEXT PRIMARY KEY 但**没写 NOT NULL**，
        # 漏掉这一列 SQLite 会静默存成 NULL（不报错），随后给这家建联系人时
        # FOREIGN KEY 才会炸出来 —— 很难查。所以这里把 id 放在第一列。
        cols = ["id"] + list(vals)
        conn.execute(
            f"INSERT INTO customers ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [cid] + list(vals.values()))
        if not conn.execute("SELECT 1 FROM customers WHERE id=?", (cid,)).fetchone():
            raise HTTPException(500, "客户写入失败（id 未落库）")
        # Initial fixed owner: authenticated creator (single-login compatibility = Alex).
        # Do not accept owner IDs submitted in a browser payload.
        actor_id, assignment_source = MULTI_SALES.trusted_new_customer_actor(request)
        MULTI_SALES.assign_new_customer(
            conn, cid, user_id=actor_id, source=assignment_source,
            performed_by_user_id=actor_id if assignment_source == "manual_create" else None,
        )
        _diff(conn, "customers", cid, {}, vals, payload.reason or "Agent 新建客户")

        contact_id = None
        if payload.contact:
            cv = {k: getattr(payload.contact, k) for k in CONTACT_FIELDS
                  if getattr(payload.contact, k) is not None}
            contact_id = IdGen(conn, "contacts", "CON").next()
            cols = ["id", "customer_id"] + list(cv)
            conn.execute(
                f"INSERT INTO contacts ({','.join(cols)})"
                f" VALUES ({','.join('?' * len(cols))})",
                [contact_id, cid] + list(cv.values()))
            if cv.get("is_primary"):
                conn.execute("UPDATE contacts SET is_primary=0 WHERE customer_id=? AND id<>?",
                             (cid, contact_id))

        eid = None
        if payload.event:
            ev = payload.event
            if not ev.contact_id and contact_id:
                ev = ev.model_copy(update={"contact_id": contact_id})
            eid = _insert_event(conn, cid, ev)
            _touch_customer(conn, cid, ev.occurred_at_bj, None)
        if vals.get("status") == "样品/报价中":
            _project_commercial_safe(conn, customer_id=cid)

        conn.commit()
        return {"ok": True, "created": True, "id": cid, "contact_id": contact_id,
                "event_id": eid}
    finally:
        conn.close()


class CustomerHandoffIn(BaseModel):
    to_user_id: str
    reason: str


@router.post("/customers/{cid}/handoff")
def handoff_customer(cid: str, payload: CustomerHandoffIn, request: Request):
    """Admin-only explicit transfer, disabled until trusted multi-user sessions."""
    if os.environ.get("CRM_MULTI_USER_AUTH") != "1":
        raise HTTPException(423, "多人身份尚未启用，客户负责人暂不允许转交")
    actor_user_id = getattr(request.state, "crm_user_id", None)
    if not actor_user_id:
        raise HTTPException(401, "缺少可信员工会话")
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = MULTI_SALES.transfer_customer(
            conn, cid, to_user_id=payload.to_user_id,
            performed_by_user_id=actor_user_id, reason=payload.reason,
        )
        conn.commit()
        return {"ok": True, **result}
    except MULTI_SALES.AssignmentError as exc:
        conn.rollback()
        raise HTTPException(409, str(exc))
    finally:
        conn.close()


class BulkEventsIn(BaseModel):
    events: List[EventIn]
    reason: Optional[str] = None


@router.post("/customers/{cust}/events/bulk")
def bulk_events(cust: str, payload: BulkEventsIn):
    """Original admin's manual batch; transport importers stay separate.

    Human-provided email/WA export text is unverified until a real connector
    proves the source. It must not enter the authenticated-reply lifecycle.
    """
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        BUSINESS._active_owner(conn,"usr_alex",cust)
        result=MANUAL_EVENTS.bulk(conn,"usr_alex",cust,payload,actor=ACTOR)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ================================================================ 背调资料
ProfileIn = PROFILE_SHARED.ProfileIn


@router.get("/customers/{cid}/profile")
def get_profile(cid: str):
    """读取背调资料（markdown 原文）。"""
    conn = get_conn()
    try:
        return PROFILE_SHARED.read(conn,cid)
    finally:
        conn.close()


@router.put("/customers/{cid}/profile")
def put_profile(cid: str, payload: ProfileIn):
    """写入背调资料。Agent 调研完直接把 markdown 灌进来。

    mode=append 用于「又查到一些」的场景：追加到末尾并加小标题，
    不会把之前人写的调研覆盖掉。
    """
    conn = get_conn()
    try:
        result=PROFILE_SHARED.write(conn,cid,payload,actor=ACTOR)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ================================================================ 一次拿全（Agent 读入口）
@router.get("/customers/{cid}/full")
def get_full(cid: str, events_limit: int = 300):
    """一个请求拿到该客户的**全部**上下文。

    Agent 通常要「先读清楚再动手」，分散调 5 个接口既慢又容易漏。
    这里一次给全：客户字段 + 背调资料 + 联系人 + 事件 + 待办 + 报价 +
    邮件草稿 + 变更历史 + 推荐发送时间 + 节奏。
    """
    conn = get_conn()
    try:
        card = Q.customer_card(conn, cid)
        if not card:
            raise HTTPException(404, f"customer {cid} not found")
        prof = card.pop("profile_md", None)
        evs = [dict(r) for r in conn.execute(
            """SELECT e.*, ct.name contact_name, ct.email contact_email
               FROM events e LEFT JOIN contacts ct ON ct.id=e.contact_id
               WHERE e.customer_id=? AND (
                   e.source IS NULL OR
                   e.source NOT LIKE 'signed_manual_private:%' OR
                   e.source LIKE 'signed_manual_private:usr_alex:%')
               ORDER BY (e.occurred_at_bj IS NULL), e.occurred_at_bj DESC, e.id DESC
               LIMIT ?""", (cid, events_limit))]
        tasks = [dict(r) for r in conn.execute(
            """SELECT t.* FROM tasks t
               WHERE t.customer_id=?
                 AND NOT EXISTS(
                     SELECT 1 FROM task_timeline_archive a WHERE a.task_id=t.id
                 )
               ORDER BY (t.status<>'open'),(t.due_date IS NULL),t.due_date,t.id""",
            (cid,))]
        quotes = [dict(r) for r in conn.execute(
            "SELECT * FROM quotes WHERE customer_id=? ORDER BY id DESC", (cid,))]
        emails = []
        for r in conn.execute(
                """SELECT e.*, ct.name contact_name, ct.email contact_email,
                          t.action task_action, t.status task_status
                   FROM email_outbox e
                   LEFT JOIN contacts ct ON ct.id=e.contact_id
                   LEFT JOIN tasks t ON t.id=e.task_id
                   WHERE e.customer_id=?
                   ORDER BY e.updated_at DESC, e.id DESC""", (cid,)):
            d = dict(r)
            raw = d.pop("attachments_json", None)
            try:
                d["attachments"] = json.loads(raw or "[]")
            except (TypeError, json.JSONDecodeError):
                d["attachments"] = []
            d["approval_valid"] = EOS.approval_valid(d)
            emails.append(d)
        return {"customer": card, "profile_markdown": prof or "",
                "contacts": card.get("contacts", []), "events": evs,
                "tasks": tasks, "quotes": quotes, "email_outbox": emails,
                "changes": SV.changes_of(conn, "customers", cid, 100),
                "taxonomy": {"statuses": TAX_STATUSES,
                             "stop_development_reasons": TAX_STOP_DEVELOPMENT_REASONS,
                             "event_types": TAX_EVENT_TYPES,
                             "intents": TAX_INTENTS, "verify_results": TAX_VERIFY_RESULTS}}
    finally:
        conn.close()


@router.delete("/customers/{cid}")
def delete_customer(cid: str, confirm: str = ""):
    """删除客户（连带联系人/事件/待办/报价/邮件草稿，数据库级联）。

    ⚠️ 不可逆。必须显式传 `confirm=<客户名>` 才会执行，
    防止 Agent 误把「把这家标记为不再开发」写成删除。
    如果只是想停掉，请用 PATCH /api/customers/{cid}/fields 改 status。
    """
    conn = get_conn()
    try:
        r = _need(conn, "customers", cid)
        if (confirm or "").strip() != (r["name"] or "").strip():
            raise HTTPException(
                400, f"需要确认：请传 confirm={r['name']!r}。"
                     f"若只是想停止跟进，请改 status 而不是删除。")
        n = {t: conn.execute(f"SELECT COUNT(*) FROM {t} WHERE customer_id=?",
                             (cid,)).fetchone()[0]
             for t in ("contacts", "events", "tasks", "quotes", "email_outbox")}
        conn.execute("DELETE FROM customers WHERE id=?", (cid,))
        SV.log_change(conn, "customers", cid, "deleted",
                      r["name"], f"连带 contacts={n['contacts']} events={n['events']} "
                      f"tasks={n['tasks']} quotes={n['quotes']} email_outbox={n['email_outbox']}", actor=ACTOR)
        S.reindex(conn)
        conn.commit()
        return {"ok": True, "deleted": cid, "cascaded": n}
    finally:
        conn.close()


# ================================================================ UP-05 邮箱核验
class VerifyIn(BaseModel):
    check_mx: bool = True
    reason: Optional[str] = None


def _do_verify(conn, contact: dict, check_mx: bool, reason: Optional[str]) -> dict:
    res = EC.check(contact.get("email"), check_mx=check_mx)
    after = {
        "email_mx": 1 if res.get("mx_status") == "ok" else (0 if res.get("mx_status") == "none" else None),
        "verify_result": res["result"],
        "verify_note": res.get("note"),
        "verified_at": now_str(),
    }
    before = {k: contact.get(k) for k in after}
    conn.execute(
        """UPDATE contacts SET email_mx=?, verify_result=?, verify_note=?, verified_at=?
           WHERE id=?""",
        (after["email_mx"], after["verify_result"], after["verify_note"],
         after["verified_at"], contact["id"]),
    )
    # 「无MX / 语法非法」视为该地址不可用，自动标记禁止发送（可人工撤销）
    auto_dnd = res["result"] in ("无MX", "语法非法")
    if auto_dnd and not contact.get("is_do_not_send"):
        conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id=?", (contact["id"],))
        before["is_do_not_send"], after["is_do_not_send"] = 0, 1
    _diff(conn, "contacts", contact["id"], before, after, reason or "邮箱核验")
    return {"id": contact["id"], "email": contact.get("email"),
            **after, "auto_dnd": bool(auto_dnd and res["result"] in ("无MX", "语法非法")),
            "mx_hosts": res.get("mx_records") or []}


@router.post("/contacts/{cid}/verify")
def verify_contact(cid: str, payload: VerifyIn = VerifyIn()):
    conn = get_conn()
    try:
        c = _need(conn, "contacts", cid)
        out = _do_verify(conn, c, payload.check_mx, payload.reason)
        conn.commit()
        return {"ok": True, "result": out}
    finally:
        conn.close()


@router.post("/customers/{cust}/verify-emails")
def verify_customer_emails(cust: str, payload: VerifyIn = VerifyIn()):
    """核验该客户全部有邮箱的联系人。"""
    conn = get_conn()
    try:
        _need(conn, "customers", cust)
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? AND COALESCE(email,'')<>''"
            " ORDER BY is_primary DESC, is_fallback DESC, id", (cust,))]
        out = [_do_verify(conn, c, payload.check_mx, payload.reason) for c in rows]
        conn.commit()
        ok = sum(1 for o in out if o["verify_result"] == "通过")
        return {"ok": True, "total": len(out), "passed": ok,
                "failed": len(out) - ok, "items": out}
    finally:
        conn.close()


@router.post("/contacts/bulk-verify")
def bulk_verify(limit: int = 20, only_unverified: bool = True, check_mx: bool = True):
    """批量核验待核验邮箱（默认只跑还没核验过的，避免重复打 DNS）。"""
    conn = get_conn()
    try:
        where = ["COALESCE(email,'')<>''", "COALESCE(is_do_not_send,0)=0"]
        if only_unverified:
            where.append("COALESCE(verify_result,'')=''")
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM contacts WHERE {' AND '.join(where)} "
            "ORDER BY (verify_result IS NOT NULL), id LIMIT ?", (limit,))]
        out = [_do_verify(conn, c, check_mx, "批量核验") for c in rows]
        conn.commit()
        return {"ok": True, "total": len(out),
                "passed": sum(1 for o in out if o["verify_result"] == "通过"),
                "items": out}
    finally:
        conn.close()


# ================================================================ UP-06 主/回退
class ContactIn(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    role_class: Optional[str] = None
    level: Optional[str] = None
    email: Optional[str] = None
    email_type: Optional[str] = None
    phone: Optional[str] = None
    whatsapp: Optional[str] = None
    wechat: Optional[str] = Field(default=None,max_length=80)
    email_status: Optional[str] = None
    is_primary: Optional[int] = None
    is_fallback: Optional[int] = None
    is_do_not_send: Optional[int] = None
    notes: Optional[str] = None
    reason: Optional[str] = None


def _apply_contact(conn, cid: str, payload: ContactIn) -> dict:
    before = _need(conn, "contacts", cid)
    if payload.is_do_not_send==1:
        import lanjing_intake_trial_service as CARD
        if payload.reason in CARD.CARD_IMPORT_AUDITS:
            raise HTTPException(409,"名片未核验不是禁联；请保留待核验状态，真实禁联需独立证据")
    after = {}
    for f in CONTACT_FIELDS:
        v = getattr(payload, f)
        if v is not None:
            after[f] = v
    # 主 / 回退互斥：同一客户下各只留一个
    if after.get("is_primary") == 1:
        conn.execute("UPDATE contacts SET is_primary=0 WHERE customer_id=? AND id<>?",
                     (before["customer_id"], cid))
    if after.get("is_fallback") == 1:
        conn.execute("UPDATE contacts SET is_fallback=0 WHERE customer_id=? AND id<>?",
                     (before["customer_id"], cid))
    if after.get("is_primary") == 1 and after.get("is_do_not_send") == 1:
        raise HTTPException(400, "推荐收件人不能同时标记为禁止发送")
    if after.get("email") and after["email"] != before.get("email"):
        after.setdefault("verify_result", "")   # 换邮箱 → 核验状态作废
        after.setdefault("verified_at", None)
        after.setdefault("email_mx", None)
        after.setdefault("verify_note", None)
    if not after:
        return {"ok": True, "unchanged": True, "id": cid}
    sets = ", ".join(f"{k}=?" for k in after)
    conn.execute(f"UPDATE contacts SET {sets} WHERE id=?", list(after.values()) + [cid])
    n = _diff(conn, "contacts", cid, {k: before.get(k) for k in after}, after,
              payload.reason or "联系人维护")
    return {"ok": True, "id": cid, "changed": n, "contact": _row(
        conn, "SELECT * FROM contacts WHERE id=?", (cid,))}


@router.patch("/contacts/{cid}")
def patch_contact(cid: str, payload: ContactIn):
    conn = get_conn()
    try:
        out = _apply_contact(conn, cid, payload)
        conn.commit()
        return out
    finally:
        conn.close()


@router.post("/customers/{cust}/contacts")
def create_contact(cust: str, payload: ContactIn):
    conn = get_conn()
    try:
        _need(conn, "customers", cust)
        vals = {f: getattr(payload, f) for f in CONTACT_FIELDS
                if getattr(payload, f) is not None}
        import lanjing_intake_trial_service as CARD
        original_card_import=(payload.reason==CARD.CARD_IMPORT_AUDIT and "历史展会名片" in str(payload.notes or ""))
        if original_card_import:
            vals["is_do_not_send"]=0
            vals["email_status"]="unverified"
            vals["verify_result"]="待核验"
            vals["verify_note"]="original_material_verification_pending" if vals.get("email") else "original_card_no_email"
            claim=CARD._original_claim(conn,cust,vals)
            if claim:
                vals["source"]=claim["source"]
                vals["verify_note"]=CARD.CARD_PENDING_NOTE
        cid = IdGen(conn, "contacts", "CON").next()
        cols = ["id", "customer_id"] + list(vals)
        conn.execute(
            f"INSERT INTO contacts ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [cid, cust] + list(vals.values()),
        )
        if vals.get("is_primary") == 1:
            conn.execute("UPDATE contacts SET is_primary=0 WHERE customer_id=? AND id<>?",
                         (cust, cid))
        if vals.get("is_fallback") == 1:
            conn.execute("UPDATE contacts SET is_fallback=0 WHERE customer_id=? AND id<>?",
                         (cust, cid))
        _diff(conn, "contacts", cid, {}, vals, payload.reason or "新增联系人")
        conn.commit()
        return {"ok": True, "id": cid}
    finally:
        conn.close()


@router.delete("/contacts/{cid}")
def delete_contact(cid: str):
    conn = get_conn()
    try:
        c = _need(conn, "contacts", cid)
        conn.execute("DELETE FROM contacts WHERE id=?", (cid,))
        _diff(conn, "contacts", cid, {"email": c.get("email"), "name": c.get("name")},
              {"deleted": 1}, "删除联系人")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def _validate_quote_opportunity(conn, customer_id: str, opportunity_id: Optional[str]) -> Optional[str]:
    oid = str(opportunity_id or "").strip()
    if not oid:
        return None
    row = conn.execute(
        "SELECT id,customer_id FROM sales_opportunities WHERE id=?", (oid,)
    ).fetchone()
    if not row:
        raise HTTPException(404, f"商机 {oid} 不存在")
    if row["customer_id"] != customer_id:
        raise HTTPException(409, f"商机 {oid} 不属于客户 {customer_id}")
    return oid


# ================================================================ UP-09 报价结构化
class QuoteIn(BaseModel):
    opportunity_id: Optional[str] = None
    product_code: Optional[str] = None
    product_name: Optional[str] = None
    price: Optional[float] = None
    currency: Optional[str] = None
    unit: Optional[str] = None
    term: Optional[str] = None
    incoterm: Optional[str] = None
    destination: Optional[str] = None
    qty: Optional[str] = None
    moq: Optional[str] = None
    packing: Optional[str] = None
    valid_until: Optional[str] = None
    note: Optional[str] = None
    actual_payment_terms: Optional[str] = None
    payment_on_time: Optional[int] = None
    payment_note: Optional[str] = None
    event_id: Optional[str] = None
    reason: Optional[str] = None


QUOTE_FIELDS = list(QuoteIn.model_fields.keys())  # type: ignore[attr-defined]


@router.post("/customers/{cust}/quotes")
def create_quote(cust: str, payload: QuoteIn):
    conn = get_conn()
    try:
        _need(conn, "customers", cust)
        if payload.event_id and not conn.execute(
                "SELECT 1 FROM events WHERE id=? AND customer_id=?",
                (payload.event_id,cust)).fetchone():
            raise HTTPException(409, "报价引用的沟通记录不存在或不属于当前客户")
        if payload.payment_on_time is not None and payload.payment_on_time not in (0, 1):
            raise HTTPException(400, "payment_on_time 仅允许 0（逾期/异常）、1（按时回款）或 null")
        vals = {f: getattr(payload, f) for f in QUOTE_FIELDS
                if f not in {"reason", "opportunity_id"} and getattr(payload, f) is not None}
        vals["opportunity_id"] = _validate_quote_opportunity(conn, cust, payload.opportunity_id)
        vals["created_at"] = now_str()
        qid = IdGen(conn, "quotes", "QUO").next()
        cols = ["id", "customer_id"] + list(vals)
        conn.execute(
            f"INSERT INTO quotes ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [qid, cust] + list(vals.values()),
        )
        _diff(conn, "quotes", qid, {}, vals, payload.reason or "登记报价")
        conn.commit()
        return {"ok": True, "id": qid}
    finally:
        conn.close()


@router.patch("/quotes/{qid}")
def patch_quote(qid: str, payload: QuoteIn):
    conn = get_conn()
    try:
        before = _need(conn, "quotes", qid)
        if payload.payment_on_time is not None and payload.payment_on_time not in (0, 1):
            raise HTTPException(400, "payment_on_time 仅允许 0（逾期/异常）、1（按时回款）或 null")
        after = {f: getattr(payload, f) for f in QUOTE_FIELDS
                 if f not in {"reason", "opportunity_id"} and getattr(payload, f) is not None}
        if "event_id" in after and after["event_id"] and not conn.execute(
                "SELECT 1 FROM events WHERE id=? AND customer_id=?",
                (after["event_id"],before["customer_id"])).fetchone():
            raise HTTPException(409, "报价引用的沟通记录不属于当前客户")
        if "opportunity_id" in payload.model_fields_set:
            after["opportunity_id"] = _validate_quote_opportunity(conn, before["customer_id"], payload.opportunity_id)
        if not after:
            return {"ok": True, "unchanged": True}
        conn.execute(f"UPDATE quotes SET {', '.join(f'{k}=?' for k in after)} WHERE id=?",
                     list(after.values()) + [qid])
        n = _diff(conn, "quotes", qid, {k: before.get(k) for k in after}, after,
                  payload.reason or "修改报价")
        conn.commit()
        return {"ok": True, "changed": n}
    finally:
        conn.close()


@router.delete("/quotes/{qid}")
def delete_quote(qid: str):
    conn = get_conn()
    try:
        q = _need(conn, "quotes", qid)
        conn.execute("DELETE FROM quotes WHERE id=?", (qid,))
        _diff(conn, "quotes", qid,
              {"product_code": q.get("product_code"), "price": q.get("price")},
              {"deleted": 1}, "删除报价")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


# ================================================================ UP-10 附件台账
class AttachIn(BaseModel):
    files: List[str]
    mode: str = "add"          # add / set / remove
    related_products: Optional[List[str]] = None
    reason: Optional[str] = None


@router.patch("/events/{eid}/attachments")
def patch_attachments(eid: str, payload: AttachIn):
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=MANUAL_EVENTS.edit_attachments(conn,"usr_alex",eid,
            MANUAL_EVENTS.ManualAttachmentsIn.model_validate(payload.model_dump()),
            actor=ACTOR)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class EventPatch(BaseModel):
    data: Dict[str, Any]
    reason: Optional[str] = None


@router.patch("/events/{eid}")
def patch_event(eid: str, payload: EventPatch):
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=MANUAL_EVENTS.edit_note(conn,"usr_alex",eid,
             MANUAL_EVENTS.ManualEventPatch.model_validate(
                 payload.model_dump()),actor=ACTOR)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.patch("/events/{eid}/maintenance")
def maintain_event(eid: str, payload: COMM_MAINTENANCE.MaintenanceIn):
    """Alex original CRM uses the same source-safe maintenance engine."""
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=COMM_MAINTENANCE.maintain(conn,"usr_alex",eid,payload)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ================================================================ UP-15 批量字段
class BulkFieldsIn(BaseModel):
    ids: List[str]
    fields: Dict[str, Any]
    reason: Optional[str] = None


SCORE_FIELDS = {"score"}


@router.post("/customers/bulk-fields")
def bulk_fields(payload: BulkFieldsIn):
    """给选中的客户批量写同一组字段（补全工作台用）。"""
    conn = get_conn()
    try:
        fields = {k: v for k, v in (payload.fields or {}).items()
                  if k in CUSTOMER_FIELDS and k not in {"stop_reason", "stop_note"}
                  and v not in (None, "") }
        if not fields or not payload.ids:
            raise HTTPException(400, "ids 与 fields 均为必填，且字段需在白名单内")
        for k in fields:
            if k in SCORE_FIELDS:
                try:
                    fields[k] = int(fields[k])
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{k} 需为整数")
        n_ok, changed = 0, 0
        for cid in payload.ids:
            before = _row(conn, "SELECT * FROM customers WHERE id=?", (cid,))
            if not before:
                continue
            after = {k: fields[k] for k in fields if (before.get(k) or "") != (fields[k] or "")}
            if not after:
                continue
            conn.execute(f"UPDATE customers SET {', '.join(f'{k}=?' for k in after)},"
                         " updated_at=? WHERE id=?", list(after.values()) + [now_str(), cid])
            changed += _diff(conn, "customers", cid,
                             {k: before.get(k) for k in after}, after,
                             payload.reason or "批量补全")
            if after.get("status") == "样品/报价中":
                _project_commercial_safe(conn, customer_id=cid)
            n_ok += 1
        conn.commit()
        return {"ok": True, "customers_touched": n_ok, "fields_changed": changed}
    finally:
        conn.close()


class CustomerFieldsIn(BaseModel):
    fields: Dict[str, Any]
    reason: Optional[str] = None
    human_approval: bool = False


def _validate_stop_development_fields(
    fields: dict, *, effective_status: str | None,
    existing_reason: str | None = None, require_reason: bool = False,
) -> None:
    """Validate the structured stop-development record without conflating it with exclusion."""
    if "stop_reason" in fields:
        value = str(fields.get("stop_reason") or "").strip()
        if value and value not in TAX_STOP_DEVELOPMENT_REASONS:
            raise HTTPException(400, "停止开发原因不在受控选项内，请重新选择")
        fields["stop_reason"] = value or None
    if "stop_note" in fields:
        value = str(fields.get("stop_note") or "").strip()
        if len(value) > 2000:
            raise HTTPException(400, "停止开发备注不可超过2000字符")
        fields["stop_note"] = value or None
    if ("stop_reason" in fields or "stop_note" in fields) and effective_status != "不再开发":
        raise HTTPException(400, "只有状态为「不再开发」的客户才能维护停止开发记录")
    if require_reason and effective_status == "不再开发":
        reason = fields.get("stop_reason", existing_reason)
        if reason not in TAX_STOP_DEVELOPMENT_REASONS:
            raise HTTPException(400, "请选择停止开发原因后再保存")


@router.patch("/customers/{cid}/fields")
def patch_customer_fields(cid: str, payload: CustomerFieldsIn):
    conn = get_conn()
    try:
        before = _need(conn, "customers", cid)
        if "owner" in (payload.fields or {}) or "owner_user_id" in (payload.fields or {}):
            raise HTTPException(409, "客户负责人仅能通过明确的客户交接操作变更")
        after = {k: v for k, v in (payload.fields or {}).items() if k in CUSTOMER_FIELDS}
        if not after:
            raise HTTPException(400, "fields 为空或不在白名单内")
        effective_status = after.get("status", before.get("status"))
        touches_stop_record = bool({"status", "stop_reason", "stop_note"} & set(after))
        _validate_stop_development_fields(
            after, effective_status=effective_status,
            existing_reason=before.get("stop_reason"),
            require_reason=touches_stop_record and effective_status == "不再开发",
        )
        # Owner-entered location data is an explicit override, not an AI
        # inference. Keep the actual IANA zone on multi-time-zone countries
        # instead of silently treating every Russian customer as Moscow.
        if "country" in after:
            country = str(after["country"] or "").strip()
            if not country or len(country)>100:
                raise HTTPException(400, "请填写有效的客户国家（不超过100字符）")
            after["country"] = (
                "俄罗斯" if country.casefold() in {"russian federation", "russian fed."}
                else C.normalize_country(country) or country
            )
        if "region" in after:
            region = str(after["region"] or "").strip()
            if len(region)>160:
                raise HTTPException(400, "地区名称不可超过160字符")
            after["region"] = region or None
        if "tz" in after:
            timezone_name = str(after["tz"] or "").strip()
            if timezone_name:
                from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
                try:
                    ZoneInfo(timezone_name)
                except (ValueError, ZoneInfoNotFoundError):
                    raise HTTPException(400, "无效的 IANA 时区，请选择例如 Asia/Yekaterinburg")
            after["tz"] = timezone_name or None
        effective_country = after.get("country", before.get("country"))
        effective_zone = after.get("tz", before.get("tz"))
        if ("country" in after and after["country"]!=before.get("country")
                and "tz" not in after):
            # A previous explicit timezone might belong to another country.
            after["tz"] = None
            effective_zone = None
        if effective_country == "俄罗斯" and "country" in after and not effective_zone:
            raise HTTPException(400, "俄罗斯有多个时区，请选择客户所在城市对应时区")
        # 状态变更时留底原文，方便回溯归一前的写法
        if "status" in after and after["status"] != before.get("status"):
            after.setdefault("status_raw", before.get("status"))
        protect = bool(not before.get("excluded") and not before.get("merged_into")
                       and (after.get("excluded") == 1 or
                            after.get("status") in OPEN_GUARD.TERMINAL_STATUSES))
        approval = None
        if protect:
            if not payload.human_approval:
                raise HTTPException(403, "开放客户不可由系统自动排除或关闭；须在人工操作界面确认")
            approval = OPEN_GUARD.approve_human(
                conn,cid,"exclude" if after.get("excluded")==1 else "close",
                actor=ACTOR,reason=payload.reason or "人工在客户详情中确认关闭",
            )
        after["updated_at"] = now_str()
        conn.execute(f"UPDATE customers SET {', '.join(f'{k}=?' for k in after)} WHERE id=?",
                     list(after.values()) + [cid])
        if approval is not None:
            OPEN_GUARD.consume(conn,approval)
        if after.get("status") == "不再开发":
            import stopped_retained_research_cleanup as STOPPED
            STOPPED.retire(conn,customer_id=cid)
        n = _diff(conn, "customers", cid, {k: before.get(k) for k in after}, after,
                  payload.reason or "客户资料维护")
        if after.get("status") == "样品/报价中":
            _project_commercial_safe(conn, customer_id=cid)
        conn.commit()
        return {"ok": True, "changed": n,
                "customer": _row(conn, "SELECT * FROM customers WHERE id=?", (cid,))}
    finally:
        conn.close()


# ================================================================ UP-14 重复合并
class MergeIn(BaseModel):
    keep: str
    drop: str
    reason: Optional[str] = None
    human_approval: bool = False


def _ensure_table(conn, ddl: str) -> None:
    import re
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        m = re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_]+)", ddl, re.I)
        if m and DB_ACCESS.table_exists(conn, m.group(1)):
            return
    conn.execute(ddl)


@router.post("/duplicates/merge")
def merge_customers(payload: MergeIn):
    """把 drop 合并进 keep：联系人/事件/任务/报价/邮件草稿转移，drop 标记 merged_into。"""
    # Retired 2026-11-21: legacy merge permanently deleted duplicate contacts
    # and events and only repointed a subset of foreign references. Never
    # permit this destructive path even when the caller clicks confirm.
    raise HTTPException(
        410,
        "旧版合并会丢失关联记录，已停用。请使用经负责人确认的安全主从归并。",
    )
    if payload.keep == payload.drop:
        raise HTTPException(400, "keep 与 drop 不能是同一家")
    conn = get_conn()
    try:
        keep = _need(conn, "customers", payload.keep)
        drop = _need(conn, "customers", payload.drop)
        approval = None
        if not drop.get("excluded") and not drop.get("merged_into"):
            if not payload.human_approval:
                raise HTTPException(403, "开放客户合并只能经人工确认")
            approval = OPEN_GUARD.approve_human(
                conn,drop["id"],"merge",actor=ACTOR,
                reason=payload.reason or "人工在重复客户工作台中确认合并",
            )
        moved = {"contacts": 0, "events": 0, "tasks": 0, "quotes": 0, "email_outbox": 0}

        # 联系人：邮箱相同的不重复搬，只保证 keep 侧主/回退不空
        keep_emails = {str(r["email"]).lower() for r in conn.execute(
            "SELECT email FROM contacts WHERE customer_id=? AND COALESCE(email,'')<>''",
            (keep["id"],))}
        for c in conn.execute("SELECT * FROM contacts WHERE customer_id=?", (drop["id"],)):
            c = dict(c)
            em = str(c.get("email") or "").lower()
            if em and em in keep_emails:
                # A duplicate address may carry a bounce/do-not-send decision
                # that the older customer row lacks. Never discard that guard.
                if c.get("is_do_not_send"):
                    for existing in conn.execute(
                        "SELECT id,is_do_not_send FROM contacts "
                        "WHERE customer_id=? AND lower(email)=?",
                        (keep["id"], em),
                    ):
                        if not existing["is_do_not_send"]:
                            conn.execute(
                                "UPDATE contacts SET is_do_not_send=1 WHERE id=?",
                                (existing["id"],),
                            )
                            SV.log_change(
                                conn, "contacts", existing["id"], "is_do_not_send",
                                0, 1,
                                reason=f"合并联系人 {c['id']} 时继承禁发状态",
                                actor=ACTOR,
                            )
                conn.execute("DELETE FROM contacts WHERE id=?", (c["id"],))
                continue
            conn.execute("UPDATE contacts SET customer_id=? WHERE id=?", (keep["id"], c["id"]))
            moved["contacts"] += 1

        # 事件：按 source_hash 去重（同 hash 视为同一封邮件）
        keep_hashes = {r["source_hash"] for r in conn.execute(
            "SELECT source_hash FROM events WHERE customer_id=? AND source_hash IS NOT NULL",
            (keep["id"],))}
        for e in conn.execute("SELECT id, source_hash FROM events WHERE customer_id=?",
                              (drop["id"],)):
            if e["source_hash"] and e["source_hash"] in keep_hashes:
                conn.execute("DELETE FROM events WHERE id=?", (e["id"],))
                continue
            conn.execute("UPDATE events SET customer_id=? WHERE id=?", (keep["id"], e["id"]))
            moved["events"] += 1

        for t in ("tasks", "quotes", "email_outbox"):
            cur = conn.execute(f"UPDATE {t} SET customer_id=? WHERE customer_id=?",
                               (keep["id"], drop["id"]))
            moved[t] = cur.rowcount

        # 主备收件人补齐：keep 没有主收件人时，拿 drop 的第一个顶上
        if not keep.get("domain") and drop.get("domain"):
            conn.execute("UPDATE customers SET domain=? WHERE id=?", (drop["domain"], keep["id"]))
        for flag in ("is_primary", "is_fallback"):
            has = conn.execute(
                f"SELECT 1 FROM contacts WHERE customer_id=? AND {flag}=1 LIMIT 1",
                (keep["id"],)).fetchone()
            if not has:
                cand = conn.execute(
                    f"SELECT id FROM contacts WHERE customer_id=? AND COALESCE(email,'')<>'' "
                    f"AND is_do_not_send=0 ORDER BY id LIMIT 1", (keep["id"],)).fetchone()
                if cand:
                    conn.execute(f"UPDATE contacts SET {flag}=1 WHERE id=?", (cand["id"],))

        # 触达时间取两者较早/较晚，别让合并后「首次触达」变晚
        conn.execute(
            """UPDATE customers SET
                 first_touch_at = (SELECT MIN(x) FROM (SELECT first_touch_at x FROM customers WHERE id=?
                                    UNION ALL SELECT first_touch_at FROM customers WHERE id=?) AS s1 WHERE x IS NOT NULL),
                 last_touch_at  = (SELECT MAX(x) FROM (SELECT last_touch_at x FROM customers WHERE id=?
                                    UNION ALL SELECT last_touch_at FROM customers WHERE id=?) AS s2 WHERE x IS NOT NULL),
                 updated_at=? WHERE id=?""",
            (keep["id"], drop["id"], keep["id"], drop["id"], now_str(), keep["id"]))

        conn.execute(
            "UPDATE customers SET merged_into=?, excluded=1, exclude_reason=?, updated_at=? "
            "WHERE id=?",
            (keep["id"], f"已合并到 {keep['name']}", now_str(), drop["id"]))
        if approval is not None:
            OPEN_GUARD.consume(conn,approval)
        _diff(conn, "customers", drop["id"],
              {"merged_into": drop.get("merged_into"), "excluded": drop.get("excluded")},
              {"merged_into": keep["id"], "excluded": 1},
              payload.reason or f"合并进 {keep['name']}")
        _ensure_table(conn, """CREATE TABLE IF NOT EXISTS dup_dismissed (
            a TEXT NOT NULL, b TEXT NOT NULL, dismissed_at TEXT,
            PRIMARY KEY (a, b))""")
        conn.execute(
            "INSERT INTO dup_dismissed (a,b,dismissed_at) VALUES (?,?,?) "
            "ON CONFLICT(a,b) DO UPDATE SET dismissed_at=excluded.dismissed_at",
            (drop["id"], keep["id"], now_str()),
        )
        S.reindex(conn, only_missing=False)
        conn.commit()
        return {"ok": True, "keep": keep["id"], "drop": drop["id"], "moved": moved}
    finally:
        conn.close()


class DismissIn(BaseModel):
    a: str
    b: str


@router.post("/duplicates/dismiss")
def dismiss_duplicate(payload: DismissIn):
    conn = get_conn()
    try:
        _ensure_table(conn, """CREATE TABLE IF NOT EXISTS dup_dismissed (
            a TEXT NOT NULL, b TEXT NOT NULL, dismissed_at TEXT,
            PRIMARY KEY (a, b))""")
        for pair in ((payload.a, payload.b), (payload.b, payload.a)):
            conn.execute(
                "INSERT INTO dup_dismissed (a,b,dismissed_at) VALUES (?,?,?) "
                "ON CONFLICT(a,b) DO UPDATE SET dismissed_at=excluded.dismissed_at",
                (pair[0], pair[1], now_str()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.get("/duplicates/dismissed")
def list_dismissed():
    """Read-only inspection; GET must not create tables or commit writes."""
    conn = get_conn()
    try:
        import database_access as DB_ACCESS
        exists = DB_ACCESS.table_exists(conn, "dup_dismissed")
        if not exists:
            return {"total": 0, "items": []}
        rows = [dict(r) for r in conn.execute(
            "SELECT d.*, ca.name a_name, cb.name b_name FROM dup_dismissed d "
            "LEFT JOIN customers ca ON ca.id=d.a LEFT JOIN customers cb ON cb.id=d.b "
            "WHERE d.a < d.b ORDER BY d.dismissed_at DESC LIMIT 500")]
        return {"total": len(rows), "items": rows}
    finally:
        conn.close()


# ================================================================ UP-19 备份
BACKUP_KEEP = 14


@router.post("/backups")
def make_backup(keep: int = BACKUP_KEEP):
    """统一一致性备份入口（自动按当前数据库引擎调度 PG+冷归档联合备份或 SQLite VACUUM INTO）。

    复用 server/backup.py 的实现，保证「定时任务备份」与「页面点按钮备份」
    行为一致（同样的命名避重与轮转规则）。
    """
    import backup as BK
    try:
        r = BK.make_backup(keep)
    except SystemExit as e:
        raise HTTPException(404, str(e))
    except Exception as e:                        # 磁盘满 / 权限等
        raise HTTPException(500, f"备份失败：{e}")
    return {"ok": True, "file": r["file"], "dir": r["dir"],
            "engine": r.get("engine", "sqlite"),
            "size_kb": r["size_kb"], "removed": r["removed"], "kept": r["kept"]}


@router.post("/reindex")
def do_reindex():
    conn = get_conn()
    try:
        n = S.reindex(conn, only_missing=False)
        return {"ok": True, "indexed": n}
    finally:
        conn.close()


# ================================================================ UP-08 产品库
class ProductIn(BaseModel):
    code: str
    name: Optional[str] = None
    cas: Optional[str] = None
    category: Optional[str] = None
    applications: Optional[str] = None


@router.post("/products")
def upsert_product(payload: ProductIn):
    conn = get_conn()
    try:
        if not payload.code.strip():
            raise HTTPException(400, "code 必填")
        before = _row(conn, "SELECT * FROM products WHERE code=?", (payload.code,))
        vals = {k: getattr(payload, k) for k in ("name", "cas", "category", "applications")}
        if before:
            conn.execute(
                "UPDATE products SET name=?,cas=?,category=?,applications=? WHERE code=?",
                (vals["name"], vals["cas"], vals["category"], vals["applications"], payload.code))
        else:
            conn.execute(
                "INSERT INTO products (code,name,cas,category,applications) VALUES (?,?,?,?,?)",
                (payload.code, vals["name"], vals["cas"], vals["category"], vals["applications"]))
        _diff(conn, "products", payload.code, before or {}, vals, "产品资料维护")
        conn.commit()
        return {"ok": True, "code": payload.code, "created": before is None}
    finally:
        conn.close()


@router.post("/products/bulk")
def bulk_products(items: List[ProductIn]):
    conn = get_conn()
    try:
        n = 0
        for it in items:
            if not (it.code or "").strip():
                continue
            before = _row(conn, "SELECT * FROM products WHERE code=?", (it.code,))
            vals = {k: getattr(it, k) for k in ("name", "cas", "category", "applications")}
            if before:
                conn.execute(
                    "UPDATE products SET name=?,cas=?,category=?,applications=? WHERE code=?",
                    (vals["name"], vals["cas"], vals["category"], vals["applications"], it.code))
            else:
                conn.execute(
                    "INSERT INTO products (code,name,cas,category,applications) VALUES (?,?,?,?,?)",
                    (it.code, vals["name"], vals["cas"], vals["category"], vals["applications"]))
            n += 1
        conn.commit()
        return {"ok": True, "upserted": n,
                "total": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]}
    finally:
        conn.close()


class ImportReportIn(BaseModel):
    source_file: str
    rows_read: int = 0
    rows_created: int = 0
    rows_merged: int = 0
    rows_skipped: int = 0
    notes: Optional[str] = None


@router.post("/imports")
def add_import(payload: ImportReportIn):
    conn = get_conn()
    try:
        iid = IdGen(conn, "imports", "IMP").next()
        conn.execute(
            """INSERT INTO imports (id,source_file,source_sha256,imported_at,rows_read,
               rows_created,rows_merged,rows_skipped,notes) VALUES (?,?,?,?,?,?,?,?,?)""",
            (iid, payload.source_file, None, now_str(), payload.rows_read,
             payload.rows_created, payload.rows_merged, payload.rows_skipped, payload.notes))
        conn.commit()
        return {"ok": True, "id": iid}
    finally:
        conn.close()
