"""Durable, bounded AI-human-clarification loop for inbound email replies.

The provider is only allowed to ask precise missing *blocking* business facts;
this service owns task/notification persistence, answers, resume leases and audit.
Never grants approval, scheduling, dispatch, or unverified REACH/price claims.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from db import IdGen, now_str
import notification_service as NS
import services as SV

MAX_ROUNDS=2
MAX_RESUMES=3
KEY_PREFIX="reply-clarification:"
ANSWERS={"yes","no","unknown","text"}


def source_hash(inbound: dict) -> str:
    fields=[str(inbound.get(k) or "") for k in (
        "id","message_id","subject","body_text","received_at_bj")]
    return hashlib.sha256("\u241f".join(fields).encode()).hexdigest()


def latest(conn, inbound_id: str,*,repository=None) -> dict | None:
    from approval_evidence_repository import EvidenceRepository
    row=(repository or EvidenceRepository(conn)).latest_clarification(inbound_id)
    if not row:return None
    data=dict(row)
    data["questions"]=json.loads(data.pop("questions_json"))
    data["answers"]=json.loads(data.pop("answers_json") or "[]")
    return data


def by_id(conn, record_id: str) -> dict | None:
    row=conn.execute("SELECT * FROM ai_reply_clarifications WHERE id=?",
                     (record_id,)).fetchone()
    if not row:return None
    result=dict(row)
    result["questions"]=json.loads(result.pop("questions_json"))
    result["answers"]=json.loads(result.pop("answers_json") or "[]")
    return result


def list_pending(conn, *, limit=50) -> list[dict]:
    rows=conn.execute(
        """SELECT q.*,i.subject inbound_subject,i.from_addr,
                  c.name customer_name
           FROM ai_reply_clarifications q
           JOIN email_inbound i ON i.id=q.inbound_id
           JOIN customers c ON c.id=q.customer_id
           WHERE q.state='pending'
           ORDER BY q.created_at,q.id LIMIT ?""",(max(1,min(limit,100)),)
    ).fetchall()
    items=[]
    for row in rows:
        d=dict(row)
        d["questions"]=json.loads(d.pop("questions_json"))
        d.pop("answers_json",None)
        items.append(d)
    return items


def _employee_scope(conn, uid):
    import multi_sales_private_channels as PRIVATE
    import multi_sales_employee_operations as OPS
    OPS._verify(conn, uid)
    mail, args = PRIVATE.email_row(conn, uid, "i", "email_inbound")
    return ("c.owner_user_id=? AND i.customer_id=q.customer_id AND "+mail,
            [uid, *args])


def employee_pending(conn, uid, *, limit=50):
    predicate, args = _employee_scope(conn, uid)
    joins = (" FROM ai_reply_clarifications q JOIN email_inbound i ON i.id=q.inbound_id"
             " JOIN customers c ON c.id=q.customer_id WHERE "+predicate)
    counts={r["state"]:r["n"] for r in conn.execute(
        "SELECT q.state,COUNT(*) n"+joins+" GROUP BY q.state",args)}
    rows=conn.execute("SELECT q.*,i.subject inbound_subject,i.from_addr,c.name customer_name"
                      +joins+" AND q.state='pending' ORDER BY q.created_at,q.id LIMIT ?",
                      (*args,max(1,min(limit,100))))
    items=[]
    for row in rows:
        d=dict(row)
        d["questions"]=json.loads(d.pop("questions_json"))
        d.pop("answers_json",None)
        items.append(d)
    return {"ok":True,"items":items,"counts":counts,"scope":"current_employee_mailbox_and_customer"}


def employee_can_answer(conn, uid, question_id):
    predicate,args=_employee_scope(conn,uid)
    return bool(conn.execute(
        "SELECT 1 FROM ai_reply_clarifications q JOIN email_inbound i ON i.id=q.inbound_id"
        " JOIN customers c ON c.id=q.customer_id WHERE q.id=? AND "+predicate,
        (question_id,*args)).fetchone())


def _questions(raw: dict) -> list[dict]:
    source=raw.get("blocking_questions") or []
    if not isinstance(source,list):
        raise ValueError("blocking_questions must be an array")
    out=[]
    for i,q in enumerate(source[:3]):
        if not isinstance(q,dict):continue
        question=" ".join(str(q.get("question") or "").split())[:500]
        reason=" ".join(str(q.get("why_required") or "").split())[:500]
        kind=str(q.get("answer_type") or "yes_no_text")
        if kind not in {"yes_no_text","text"}:kind="yes_no_text"
        if len(question)<10 or not reason:continue
        out.append({"id":f"q{i+1}","question":question,
                    "why_required":reason,"answer_type":kind})
    return out


def request(conn, inbound: dict, raw: dict, *, analysis_id: str | None,
            input_hash: str, source_actor: str = 'email_ai_provider') -> dict | None:
    questions=_questions(raw)
    if not questions:return None
    inbound_id=inbound["id"]
    current=latest(conn,inbound_id)
    if current and current["state"] in {"pending","answered"}:
        return current
    if current and current["state"]=="resuming":
        previous=[x["question"].casefold() for x in current["questions"]]
        new=[x["question"].casefold() for x in questions]
        if previous==new:
            conn.execute("UPDATE ai_reply_clarifications SET state='manual_review',updated_at=? WHERE id=?",
                         (now_str(),current["id"]))
            NS.upsert_notification(
                conn,dedupe_key=KEY_PREFIX+current["id"]+":failed",
                kind="agent_ai_safety_block",severity="warning",
                title="AI 重复询问已答问题，需人工接管",
                body="已保存人工答案；Provider重复提出相同问题，停止自动循环。",
                customer_id=inbound["customer_id"])
            return {"state":"manual_review","reason":"same_human_question_already_answered"}
        conn.execute("UPDATE ai_reply_clarifications SET state='completed',updated_at=? WHERE id=?",
                     (now_str(),current["id"]))
    if current and (current["round"]>=MAX_ROUNDS or current["state"]=="manual_review"):
        conn.execute("UPDATE ai_reply_clarifications SET state='manual_review',updated_at=? WHERE id=?",
                     (now_str(),current["id"]))
        NS.upsert_notification(
            conn,dedupe_key=KEY_PREFIX+current["id"]+":failed",
            kind="agent_ai_safety_block",severity="warning",
            title="AI 澄清已达两轮上限，需人工接管",
            body="AI无法在两轮澄清内完成安全草稿；停止自动提问。",
            customer_id=inbound["customer_id"])
        return {"state":"manual_review","reason":"maximum_clarification_rounds"}
    round_no=1 if not current else current["round"]+1
    question_id=f"AIQ-{hashlib.sha256((inbound_id+':'+str(round_no)).encode()).hexdigest()[:18]}"
    customer_id=inbound["customer_id"]
    origin=source_hash(inbound)
    stamp=now_str()
    # Separate human-only task; do not change the reply-review/send task itself.
    task_id=IdGen(conn,"tasks","TSK").next()
    question_text="\n".join("- "+x["question"] for x in questions)
    conn.execute(
        """INSERT INTO tasks(
           id,customer_id,event_id,action,due_date,kind,priority,note,status,
           created_at,updated_at,is_send,processing_state,task_type,auto_policy,
           worker_state,requires_approval)
           VALUES(?,?,?,'回答 AI 邮件起草所需业务问题',?,'action','A',?,'open',
                  ?,?,0,'needs_human','reply_ai_clarification','human_review',
                  'needs_human',0)""",
        (task_id,customer_id,inbound.get("event_id"),stamp,
         "【AI人工澄清】"+question_id+"\n"+question_text,stamp,stamp)
    )
    conn.execute(
        """INSERT INTO ai_reply_clarifications
           (id,inbound_id,customer_id,analysis_id,task_id,round,source_hash,
            questions_json,state,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,'pending',?,?)""",
        (question_id,inbound_id,customer_id,analysis_id,task_id,round_no,
         origin,json.dumps(questions,ensure_ascii=False),stamp,stamp)
    )
    NS.upsert_notification(
        conn,dedupe_key=KEY_PREFIX+question_id,kind="agent_ai_safety_block",
        severity="warning",title="AI 起草邮件需要你的业务判断",
        body=f"{inbound.get('subject') or '客户回复'}：{questions[0]['question']}",
        customer_id=customer_id,
    )
    SV.log_change(conn,"ai_reply_clarifications",question_id,"state",None,"pending",
                  reason=f"起草关键事实需人工确认；来源={source_actor}；input_hash={input_hash[:20]}；最多 {MAX_ROUNDS} 轮",
                  actor=source_actor)
    return latest(conn,inbound_id)


def answer(conn, question_id: str, answers: list[dict], *, actor="web") -> dict:
    row=conn.execute("SELECT * FROM ai_reply_clarifications WHERE id=?",(question_id,)).fetchone()
    if not row:raise ValueError("AI问题不存在")
    record=dict(row)
    if record["state"]=="answered":
        prior=json.loads(record["answers_json"] or "[]")
        if prior==answers:return latest(conn,record["inbound_id"])
        raise ValueError("已经提交回答，不能更改同一版本")
    if record["state"]!="pending":
        raise ValueError("该问题当前不是待回答状态，请刷新")
    questions=json.loads(record["questions_json"])
    by_id={str(x.get("id")):x for x in answers if isinstance(x,dict)}
    if len(by_id)!=len(questions):raise ValueError("请回答全部阻塞问题")
    clean=[]
    for q in questions:
        x=by_id.get(q["id"])
        if not x:raise ValueError("问题编号不匹配")
        choice=str(x.get("answer") or "").strip()
        note=" ".join(str(x.get("note") or "").split())[:2000]
        if choice not in ANSWERS:
            raise ValueError("回答必须是是/否/不确定/文字说明")
        if choice=="text" and len(note)<2:
            raise ValueError("文字回答不能为空")
        if q["answer_type"]=="text" and choice in {"yes","no"} and not note:
            raise ValueError("文字问题需要具体说明")
        clean.append({"id":q["id"],"question":q["question"],
                      "answer":choice,"note":note})
    original=conn.execute(
        "SELECT * FROM email_inbound WHERE id=?",(record["inbound_id"],)
    ).fetchone()
    if not original or source_hash(dict(original))!=record["source_hash"]:
        stamp=now_str()
        conn.execute("UPDATE ai_reply_clarifications SET state='stale',updated_at=? WHERE id=?",
                     (stamp,question_id))
        if record["task_id"]:
            conn.execute(
                "UPDATE tasks SET status='cancelled',processing_state='completed',"
                "updated_at=? WHERE id=? AND status='open'",
                (stamp,record["task_id"]))
        NS.resolve_notification(conn,KEY_PREFIX+question_id)
        raise ValueError("客户原文已变化；问题已标记过期，请重新分析")
    now=now_str()
    updated=conn.execute(
        """UPDATE ai_reply_clarifications SET state='answered',
           answers_json=?,answered_at=?,updated_at=?,next_retry_at=NULL
           WHERE id=? AND state='pending'""",
        (json.dumps(clean,ensure_ascii=False),now,now,question_id)
    ).rowcount
    if updated!=1:raise ValueError("问题已由其他会话处理，请刷新")
    if record["task_id"]:
        conn.execute(
            "UPDATE tasks SET status='done',processing_state='completed',"
            "worker_state='completed',done_at=?,updated_at=? "
            "WHERE id=? AND status='open'",(now,now,record["task_id"])
        )
    NS.resolve_notification(conn,KEY_PREFIX+question_id)
    SV.log_change(conn,"ai_reply_clarifications",question_id,"state",
                  "pending","answered",reason="人工业务澄清已保存，等待 AI 自动续写",
                  actor=actor)
    return latest(conn,record["inbound_id"])


def approval_errors(conn, row: dict,*,repository=None) -> list[str]:
    inbound_id=str(row.get("reply_to_inbound_id") or "").strip()
    if not inbound_id:return []
    item=latest(conn,inbound_id,repository=repository)
    if item and item["state"] in {"pending","answered","resuming","manual_review"}:
        # These are *material* blocking questions, not routine follow-up
        # suggestions. General business questions never create this state.
        return ["AI 对当前客户邮件存在待澄清业务问题，暂不能批准或发送本回复；"
                "请在今日工作台回答并等待 AI 续写"]
    return []


def feedback(batch: dict) -> str:
    lines=["CRM human answers to earlier blocking questions. "
           "These are human business statements, NOT customer quotes; "
           "unknown means the fact remains unverified."]
    for a in batch["answers"]:
        choice={"yes":"是","no":"否","unknown":"不确定","text":"文字说明"}[a["answer"]]
        lines.append(f"问题：{a['question']}；人工回答：{choice}；说明：{a['note'] or '无'}")
    return "\n".join(lines)[:3900]


def prior_human_attestation(conn, batch: dict) -> dict | None:
    """Reuse the ORIGINAL answer, never manufacture an answer to round two."""
    if int(batch.get("round") or 0)<2:
        return None
    questions=batch.get("questions") or []
    if not questions:
        return None
    import commercial_request_coverage_service as CRC
    if not all(CRC.is_reach_question(q) for q in questions):
        return None
    prev_row=conn.execute(
        """SELECT * FROM ai_reply_clarifications WHERE inbound_id=?
           AND round<? AND state='completed'
           ORDER BY round DESC LIMIT 1""",
        (batch["inbound_id"],batch["round"])
    ).fetchone()
    if not prev_row:return None
    previous=by_id(conn,prev_row["id"])
    if not previous or previous["source_hash"]!=batch["source_hash"]:
        return None
    inbound=conn.execute(
        "SELECT body_text FROM email_inbound WHERE id=?",(batch["inbound_id"],)
    ).fetchone()
    if not inbound:return None
    requirements=CRC.request(inbound["body_text"],[])
    if not CRC.human_quote_verified(feedback(previous),requirements,""):
        return None
    return previous


def reconcile_repeated_reach_questions(conn, *, limit=8) -> int:
    """System worker closes duplicate REACH requests after owner's prior YES.

    Leaves second round answers_json EMPTY. The user did NOT answer it again.
    Change log attributes this operation to the worker, not the human.
    """
    rows=conn.execute(
        "SELECT * FROM ai_reply_clarifications WHERE state IN ('pending','manual_review') AND round>1 "
        "ORDER BY created_at,id LIMIT ?",(max(1,min(int(limit),30)),)
    ).fetchall()
    resolved=0
    for r in rows:
        batch=by_id(conn,r["id"])
        previous=prior_human_attestation(conn,batch)
        if not previous:continue
        # Never override an explicit later NO/UNKNOWN from the owner.
        if any(a.get("answer") in {"no","unknown"} for a in batch.get("answers") or []):
            continue
        if batch["state"]=="manual_review" and (batch.get("last_error") or not batch.get("answers")):
            continue
        inbound=conn.execute(
            "SELECT * FROM email_inbound WHERE id=?",(batch["inbound_id"],)
        ).fetchone()
        if not inbound or source_hash(dict(inbound))!=batch["source_hash"]:
            continue
        stamp=now_str()
        success=conn.execute(
            """UPDATE ai_reply_clarifications SET state='answered',
               answered_at=COALESCE(answered_at,?),updated_at=?,next_retry_at=NULL
               WHERE id=? AND state=?""",
            (stamp,stamp,batch["id"],batch["state"])
        ).rowcount
        if not success:continue
        if batch.get("task_id"):
            conn.execute(
                "UPDATE tasks SET status='cancelled',processing_state='completed',"
                "worker_state='completed',updated_at=? "
                "WHERE id=? AND status='open'",(stamp,batch["task_id"])
            )
        NS.resolve_notification(conn,KEY_PREFIX+batch["id"])
        NS.resolve_notification(conn,KEY_PREFIX+batch["id"]+":failed")
        SV.log_change(conn,"ai_reply_clarifications",batch["id"],"state",
                      batch["state"],"answered",
                      reason=("系统识别同义REACH二次提问已由人工在前一轮明确确认；"
                              f"复用原始回答 {previous['id']}，本轮未采集/伪造新答案；"
                              "自动续写仍须人工审批邮件"),
                      actor="crm_human_attestation_reuse")
        resolved+=1
    return resolved


def feedback_for_resume(conn, batch: dict) -> str:
    previous=prior_human_attestation(conn,batch)
    if previous:
        current=feedback(batch) if batch.get("answers") else ""
        return ("CRM retained the original human confirmation. "
                "Use the earlier and later actual operator answers together. "
                "OR/registration documents are to be provided later, not yet received.\n"
                +feedback(previous)+"\n"+current)
    if batch.get("answers"):
        return feedback(batch)
    raise ValueError("没有明确的人工回答，不能自动续写")


def claim(conn, row_id: str) -> bool:
    now=now_str()
    return bool(conn.execute(
        """UPDATE ai_reply_clarifications SET state='resuming',attempts=attempts+1,
           updated_at=? WHERE id=? AND state='answered' AND attempts<?
           AND (next_retry_at IS NULL OR next_retry_at<=?)""",
        (now,row_id,MAX_RESUMES,now)
    ).rowcount)


def finish(conn, batch: dict, *, outbox_id=None, error=None, stale=False,
           manual_review=False):
    now=now_str()
    if manual_review:
        next_state="manual_review"
        retry=None
    elif error:
        next_state="stale" if stale else "answered" if batch["attempts"]<MAX_RESUMES else "manual_review"
        retry=(dt.datetime.now()+dt.timedelta(minutes=5*batch["attempts"])).strftime(
            "%Y-%m-%d %H:%M:%S") if next_state=="answered" else None
    else:
        next_state="completed"
        retry=None
    conn.execute(
        """UPDATE ai_reply_clarifications SET state=?,resumed_outbox_id=?,
           last_error=?,next_retry_at=?,updated_at=? WHERE id=? AND state='resuming'""",
        (next_state,outbox_id,str(error or "")[:600] or None,retry,now,batch["id"])
    )
    if next_state=="completed":
        NS.resolve_notification(conn,KEY_PREFIX+batch["id"]+":failed")
    if next_state=="manual_review":
        NS.upsert_notification(conn,dedupe_key=KEY_PREFIX+batch["id"]+":failed",
                               kind="agent_ai_safety_block",severity="warning",
                               title="AI 续写仍需人工接管",
                               body=f"客户回复 {batch['inbound_id']}：{error or '无法生成安全草稿'}",
                               customer_id=batch["customer_id"])
    SV.log_change(conn,"ai_reply_clarifications",batch["id"],"state","resuming",next_state,
                  reason=(str(error)[:500] if error else "AI按人工答案续写完毕/进入下一轮"),
                  actor="email_ai_sync")
    return next_state
