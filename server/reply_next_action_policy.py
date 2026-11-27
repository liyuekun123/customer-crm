"""Semantic reply decision and durable, non-sending commercial review.
No keyword classification. The provider decides meaning, CRM validates
provenance and records the next action. Owner may explicitly choose a plan.
"""
from __future__ import annotations
import datetime as dt
from zoneinfo import ZoneInfo
from db import IdGen,now_str
import services as SV

MARKER="【客户回复后商务复核】"
DECISIONS={"reply_now","review_later","close_round","adjust_strategy"}

def decision(raw):
    if not isinstance(raw,dict):return None
    action=raw.get("reply_decision")
    reason=str(raw.get("reply_decision_reason") or "").strip()
    plan=str(raw.get("recontact_plan") or "").strip()
    if action not in DECISIONS or action=="reply_now" or not reason:return None
    if any(str(raw.get(k) or "").strip() for k in ("suggested_reply_body","reply_body","suggested_reply")):
        return None
    if raw.get("blocking_questions") or raw.get("questions") or raw.get("requested_actions"):
        return None
    if action!="close_round" and not plan:return None
    if action=="close_round":days=0
    else:
        try:days=int(raw.get("review_after_days"))
        except (TypeError,ValueError):return None
        if not 1<=days<=90:return None
    return {"action":action,"reason":reason[:1000],"plan":plan[:1600],"days":days}

def due_date(customer,days,now=None):
    stamp=dt.datetime.fromisoformat(now or now_str()).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    try:zone=ZoneInfo(customer.get("tz") or "Asia/Shanghai")
    except Exception:zone=ZoneInfo("Asia/Shanghai")
    local=stamp.astimezone(zone)
    day=SV.next_workday(local.date()+dt.timedelta(days=days),customer.get("country"))
    return dt.datetime.combine(day,dt.time(10),zone).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")

def apply(conn,inbound,plan,*,actor="ai_reply_strategy",due=None,opportunity_id=None,owner_decision=False):
    """Only the exact current event. Never close another reply or overwrite
    human-authored/approved work. Idempotent transaction with existing audit."""
    cid=inbound.get("customer_id");eid=inbound.get("event_id")
    customer=conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    event=conn.execute("SELECT * FROM events WHERE id=? AND customer_id=? AND direction='in' AND event_type='客户回复'",(eid,cid)).fetchone()
    if not customer or not event or not event["occurred_at_bj"]:return {"applied":False,"reason":"missing_current_event"}
    customer=dict(customer);event=dict(event)
    if customer.get("excluded") or customer.get("merged_into") or customer.get("status") in ("暂停","不再开发","无效联系人"):
        return {"applied":False,"reason":"restricted_customer"}
    if conn.execute("""SELECT 1 FROM events WHERE customer_id=? AND direction='in'
       AND event_type IN ('客户回复','询价') AND occurred_at_bj>? LIMIT 1""",(cid,event["occurred_at_bj"])).fetchone():
        return {"applied":False,"reason":"newer_customer_reply"}
    task=conn.execute("""SELECT * FROM tasks WHERE customer_id=? AND event_id=?
       AND task_type='reply_review' AND status='open' ORDER BY updated_at DESC,id DESC LIMIT 1""",(cid,eid)).fetchone()
    if not task:return {"applied":False,"reason":"reply_task_not_open"}
    task=dict(task)
    if task.get("claimed_by") or task.get("processing_state")=="running":
        return {"applied":False,"reason":"reply_task_busy"}
    if conn.execute("""SELECT 1 FROM email_outbox WHERE reply_to_inbound_id=? AND status NOT IN
       ('cancelled','failed','rejected','expired') AND (review_held_at IS NULL OR approved_at IS NOT NULL OR sent_at IS NOT NULL)
       LIMIT 1""",(inbound["id"],)).fetchone():
        return {"applied":False,"reason":"active_reply_draft"}
    opp=opportunity_id or task.get("opportunity_id")
    if not opp:
        # Use an exact known thread/source task link, not a guess based on
        # an unrelated active opportunity under the same customer.
        parent=conn.execute("""SELECT t.opportunity_id FROM email_inbound i
           JOIN email_outbox o ON o.id=i.outbox_id AND o.customer_id=i.customer_id
           JOIN tasks t ON t.id=o.task_id AND t.customer_id=i.customer_id
           WHERE i.id=? AND i.customer_id=? AND i.event_id=?""",(inbound["id"],cid,eid)).fetchone()
        opp=(parent[0] if parent else None)
    if opp and not conn.execute("SELECT 1 FROM sales_opportunities WHERE id=? AND customer_id=?",(opp,cid)).fetchone():
        return {"applied":False,"reason":"opportunity_mismatch"}
    owner=customer.get("owner_user_id")
    if not owner:return {"applied":False,"reason":"owner_missing"}
    at=now_str();next_id=None
    if plan["action"]!="close_round":
        due=due or due_date(customer,plan["days"],at)
        existing=conn.execute("""SELECT id FROM tasks WHERE customer_id=? AND source_event_id=?
            AND note LIKE ? AND status='open' LIMIT 1""",(cid,eid,MARKER+"%")).fetchone()
        next_id=existing["id"] if existing else IdGen(conn,"tasks","TSK").next()
        if not existing:
            note=(MARKER+"\n"+f"来源回复：{eid}\n判断：{plan['reason']}\n触达策略：{plan['plan']}\n"
                "到期先核对是否已有新回复、客户需求及当前报价/供应事实。仅在有实际商务价值时拟定待审核稿；"
                "新报价、优惠、交期须重新核实，禁止编造或重复过期价格。若有更新来信，按新来信处理。")
            conn.execute("""INSERT INTO tasks(id,customer_id,event_id,source_event_id,source_task_id,opportunity_id,
                action,due_date,kind,priority,note,status,is_send,worker_state,assigned_user_id,created_by_user_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,'A',?,'open',0,'manual_only',?,?,?,?)""",
                (next_id,cid,eid,eid,task["id"],opp,"复核客户评估进展并准备有价值的再次触达",due,"action",note,owner,owner,at,at))
            SV.log_change(conn,"tasks",next_id,"status",None,"open",reason="客户回复后的定期商务复核；无发送权限",actor=actor)
    changed=conn.execute("UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",(at,at,task["id"])).rowcount
    if changed!=1:raise RuntimeError("reply review changed")
    prefix="本人判断已核验客户回复无需继续回复" if owner_decision else "AI 商务策略判断无需即时回复"
    SV.log_change(conn,"tasks",task["id"],"status","open","done",reason=prefix+"；"+plan["reason"]+"；后续任务="+str(next_id),actor=actor)
    return {"applied":True,"action":plan["action"],"next_task_id":next_id,"due_date":due,"reply_task_id":task["id"],"email_sent":False}

def supersede_review_on_new_reply(conn,cid,new_event):
    """New customer evidence invalidates ONLY this policy's pending review."""
    event=conn.execute("SELECT occurred_at_bj FROM events WHERE id=? AND customer_id=? AND direction='in'",(new_event,cid)).fetchone()
    if not event or not event[0]:return []
    rows=conn.execute("""SELECT t.id FROM tasks t JOIN events e ON e.id=t.source_event_id
        WHERE t.customer_id=? AND t.status='open' AND t.worker_state='manual_only' AND t.note LIKE ?
          AND t.source_event_id<>? AND e.occurred_at_bj<?""",(cid,MARKER+"%",new_event,event[0])).fetchall()
    ids=[]
    for r in rows:
        at=now_str()
        if conn.execute("UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",(at,at,r["id"])).rowcount:
            SV.log_change(conn,"tasks",r["id"],"status","open","done",actor="reply_strategy",reason="更新客户来信 "+new_event+" 已替代旧的等待复核计划")
            ids.append(r["id"])
    return ids
