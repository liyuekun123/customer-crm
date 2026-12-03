"""Two owner-controlled procurement research modes for existing info threads.

Pause: keep the old draft held and close its cadence task.
Parallel: leave the old thread entirely untouched while creating independently
verified new-recipient, new-thread first-contact drafts for human review.
Neither mode approves, schedules, nor sends on behalf of the employee.
"""
from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from db import now_str


def ensure_schema(conn):
    """Extend pre-existing requests in place; preserve their immutable origin."""
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn)=="postgresql":
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_manual_info_followup_requests (
        email_id TEXT PRIMARY KEY REFERENCES email_outbox(id),
        customer_id TEXT NOT NULL REFERENCES customers(id),
        requested_by TEXT NOT NULL,
        original_recipient TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        deadline_date TEXT NOT NULL
    )""")
    columns=DB_ACCESS.table_columns(conn,"lanjing_manual_info_followup_requests")
    additions={
        "mode":"TEXT NOT NULL DEFAULT 'pause'",
        "max_contacts":"INTEGER NOT NULL DEFAULT 1",
        "state":"TEXT NOT NULL DEFAULT 'research'",
        "proposed_contact_id":"TEXT",
        "new_email_id":"TEXT",
        "generation_attempts":"INTEGER NOT NULL DEFAULT 0",
        "generation_last_date":"TEXT",
        "last_reason":"TEXT",
        "updated_at":"TEXT",
    }
    for col,ddl in additions.items():
        if col not in columns:
            conn.execute(
                f"ALTER TABLE lanjing_manual_info_followup_requests "
                f"ADD COLUMN {col} {ddl}")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_manual_info_research_state
                    ON lanjing_manual_info_followup_requests(state,deadline_date)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_manual_info_followup_targets (
        email_id TEXT NOT NULL REFERENCES lanjing_manual_info_followup_requests(email_id),
        contact_id TEXT NOT NULL REFERENCES contacts(id),
        new_email_id TEXT REFERENCES email_outbox(id),
        state TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_attempt_date TEXT,
        reason TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(email_id,contact_id),
        UNIQUE(new_email_id)
    )""")


def paused_recipient(conn, customer_id: str, address: str | None) -> bool:
    """Sender-scoped cadence fence for the original info thread.

    The owner-requested pause persists even if research finishes without a
    usable contact. A NEW independently verified recipient has another email
    address and is never blocked by this fence.
    """
    addr=str(address or "").strip().lower()
    if not addr:
        return False
    import database_access as DB_ACCESS
    if not DB_ACCESS.table_exists(conn,"lanjing_manual_info_followup_requests"):
        return False
    return bool(conn.execute(
        """SELECT 1 FROM lanjing_manual_info_followup_requests
           WHERE customer_id=? AND original_recipient=?
             AND mode='pause' LIMIT 1""",
        (customer_id,addr)).fetchone())


def request(conn, owner: str, email_id: str) -> dict:
    from multi_sales_original_draft_m632 import _mine
    from lanjing_generic_recipient_review import (
        mailbox_kind_for_customer, ensure_schema as generic_schema,
        _deadline, _research_count,
    )
    import lanjing_procurement_contact_research_service as procurement
    import services as audit

    draft, _mailbox = _mine(conn,owner,email_id)
    if draft["status"] not in ("draft","awaiting_approval") or (
            draft.get("approval_status")=="approved"):
        raise HTTPException(409,"只支持未批准的通用邮箱草稿，不可更改已审批/已发送邮件")
    if any(draft.get(k) for k in (
            "approved_at","approved_content_hash","scheduled_at","sent_at",
            "smtp_message_id","email_mcp_msgid","crm_event_id")):
        raise HTTPException(409,"邮件已涉及审批或投递状态，不能通过此操作修改")
    if mailbox_kind_for_customer(
            conn,draft["customer_id"],draft.get("to_addr")) != "info":
        raise HTTPException(409,"此操作仅适用于普通 info/enquiry 联系邮箱")
    customer=conn.execute(
        "SELECT domain,excluded,merged_into FROM customers WHERE id=?",
        (draft["customer_id"],)).fetchone()
    if not customer or customer["excluded"] or customer["merged_into"]:
        raise HTTPException(409,"客户已停联或已合并，不启动自动开发研究")
    if not (customer["domain"] or "").strip():
        raise HTTPException(409,"客户尚无可靠官网域名，请先核实公司身份")
    if not conn.execute(
            """SELECT 1 FROM email_outbox WHERE customer_id=?
               AND status IN ('sent','sent_archive_failed') LIMIT 1""",
            (draft["customer_id"],)).fetchone():
        raise HTTPException(409,"此入口用于已发送首封后的跟进；新客户请走写信前研究")

    ensure_schema(conn)
    prior=conn.execute(
        "SELECT * FROM lanjing_manual_info_followup_requests WHERE email_id=?",
        (email_id,)).fetchone()
    if prior:
        if prior["mode"]!="pause":
            raise HTTPException(409,"已选择保留原线程并行开发；不能静默转换为暂停模式")
        if str(prior["original_recipient"])!=str(
                draft["to_addr"] or "").strip().lower():
            raise HTTPException(409,"此草稿收件人已改变，请重新核验当前联系人")
        reheld=False
        if not draft.get("review_held_at"):
            stamp=now_str()
            reheld=conn.execute(
                """UPDATE email_outbox SET review_held_at=?,updated_at=?
                   WHERE id=? AND review_held_at IS NULL
                     AND status IN ('draft','awaiting_approval')
                     AND approval_status!='approved'
                     AND approved_at IS NULL AND scheduled_at IS NULL
                     AND sent_at IS NULL""",(stamp,stamp,email_id)).rowcount==1
            if not reheld:
                raise HTTPException(409,"草稿状态已改变，请刷新")
            audit.log_change(
                conn,"email_outbox",email_id,"review_held_at",None,stamp,
                actor=owner,reason="本人再次暂停通用邮箱跟进；复用原采购研究请求，不重复消耗额度")
        return {"ok":True,"changed":int(reheld),"email_id":email_id,
                "customer_id":draft["customer_id"],"held":True,
                "research_requested":True,"deadline_date":prior["deadline_date"],
                "research_state":prior["state"],
                "new_email_id":prior["new_email_id"],
                "provider_called":False,"email_sent":False}

    generic_schema(conn)
    procurement.ensure_schema(conn)
    now=now_str()
    day=datetime.now(ZoneInfo("Asia/Shanghai")).date()
    deadline=_deadline(day).isoformat()
    addr=str(draft["to_addr"]).strip().lower()
    if not draft.get("review_held_at"):
        changed=conn.execute(
            """UPDATE email_outbox SET review_held_at=?,updated_at=?
               WHERE id=? AND status IN ('draft','awaiting_approval')
                 AND approval_status!='approved'
                 AND review_held_at IS NULL AND approved_at IS NULL
                 AND scheduled_at IS NULL AND sent_at IS NULL""",
            (now,now,email_id)).rowcount
        if changed!=1:
            raise HTTPException(409,"邮件已改变，请刷新再操作")
        audit.log_change(
            conn,"email_outbox",email_id,"review_held_at",None,now,
            actor=owner,reason="本人挂起待审；暂停通用邮箱后续跟进，先研究采购联系人；不审批/排程/发送")
    if draft.get("task_id"):
        original_task=conn.execute(
            "SELECT * FROM tasks WHERE id=? AND customer_id=?",
            (draft["task_id"],draft["customer_id"])).fetchone()
        if original_task and original_task["status"]=="open":
            if (original_task["claimed_by"] or
                original_task["worker_state"] in ("claimed","running","sending")):
                raise HTTPException(409,"原跟进任务正在执行；稍后刷新再暂停")
            finished=conn.execute(
                """UPDATE tasks SET status='done',done_at=?,updated_at=?,
                     processing_state='transferred_to_procurement_research',
                     worker_state='done',next_worker_at=NULL,is_send=0
                   WHERE id=? AND customer_id=? AND status='open'
                     AND claimed_by IS NULL
                     AND COALESCE(worker_state,'') NOT IN
                          ('claimed','running','sending')""",
                (now,now,draft["task_id"],draft["customer_id"])).rowcount
            if finished!=1:
                raise HTTPException(409,"原跟进任务状态已变化，请刷新")
            audit.log_change(
                conn,"tasks",draft["task_id"],"status","open","done",
                actor=owner,reason=(
                    "负责人暂停原通用邮箱跟进，该 D7/D15/D30 业务节点已转采购联系人研究；"
                    "并不代表客户回复或邮件已发送。原草稿 "+email_id+" 完整留档"))
    conn.execute(
        """INSERT INTO lanjing_manual_info_followup_requests
           (email_id,customer_id,requested_by,original_recipient,
            requested_at,deadline_date,updated_at)
           VALUES(?,?,?,?,?,?,?)""",
        (email_id,draft["customer_id"],owner,addr,now,deadline,now))
    # Reuse the bounded, zero-writing-call research signal. It deliberately
    # has no automatic resume path for an already-sent customer's D15.
    conn.execute(
        """INSERT INTO lanjing_generic_prewrite_reviews
           (customer_id,recipient,started_at,deadline_date,
            base_research_attempts,state,updated_at)
           VALUES(?,?,?,?,?,'research',?)
           ON CONFLICT(customer_id,recipient) DO UPDATE SET
             started_at=excluded.started_at,deadline_date=excluded.deadline_date,
             base_research_attempts=excluded.base_research_attempts,
             state='research',updated_at=excluded.updated_at""",
        (draft["customer_id"],addr,day.isoformat(),deadline,
         _research_count(conn,draft["customer_id"]),now))
    before=conn.execute(
        "SELECT status,next_due_at,attempt_count FROM crm_procurement_research WHERE customer_id=?",
        (draft["customer_id"],)).fetchone()
    if before and before["status"]=="running":
        research_state="already_running"
    elif before:
        conn.execute(
            """UPDATE crm_procurement_research
               SET version=?,status='deferred',next_due_at=?,updated_at=?
               WHERE customer_id=?""",
            (procurement.VERSION,now,now,draft["customer_id"]))
        research_state="queued"
        audit.log_change(
            conn,"crm_procurement_research",draft["customer_id"],
            "next_due_at",before["next_due_at"],now,actor=owner,
            reason="负责人明确要求暂停通用邮箱跟进后优先研究采购联系人；保留原研究次数及预算")
    else:
        conn.execute(
            """INSERT INTO crm_procurement_research
               (customer_id,version,status,attempt_count,next_due_at,
                created_at,updated_at) VALUES(?,?,'deferred',0,?,?,?)""",
            (draft["customer_id"],procurement.VERSION,now,now,now))
        research_state="queued"
    audit.log_change(
        conn,"email_outbox",email_id,"contact_research_request",
        None,"queued",actor=owner,
        reason="负责人启动采购联系人研究；保持原跟进稿挂起，研究结束后人工决定新联系人及邮件")
    return {"ok":True,"changed":1,"email_id":email_id,
            "customer_id":draft["customer_id"],"held":True,
            "research_requested":True,"research_state":research_state,
            "deadline_date":deadline,"provider_called":False,
            "email_sent":False}


def request_parallel(conn, owner: str, email_id: str, *, max_contacts=3) -> dict:
    """Owner-initiated new-buyer search from ANY recipient, not only info@.

    Preserve original status exactly: a held person draft remains held;
    a live info thread remains live; sent/approved/scheduled origin stays
    untouched. New leads must each use independently verified new threads.
    """
    from multi_sales_original_draft_m632 import _mine
    from lanjing_generic_recipient_review import (
        ensure_schema as generic_schema,_deadline,_research_count,
    )
    import lanjing_procurement_contact_research_service as PROCUREMENT
    import services as AUDIT
    try:count=int(max_contacts)
    except (ValueError,TypeError):raise HTTPException(422,"联系人目标数无效")
    if not 1<=count<=5:
        raise HTTPException(422,"每次最多同时开发 1 至 5 个独立联系人")
    draft,_sender=_mine(conn,owner,email_id)
    if draft["status"] not in (
            "draft","awaiting_approval","approved","scheduled",
            "sending","sent","sent_archive_failed"):
        raise HTTPException(409,"原邮件不是可继续的正常线程")
    # A held draft is a valid read-only research origin, not permission to
    # resume or send the original. A named personal mailbox is equally valid.
    customer=conn.execute(
        """SELECT domain,excluded,merged_into,owner_user_id FROM customers
           WHERE id=?""",(draft["customer_id"],)).fetchone()
    if (not customer or customer["excluded"] or customer["merged_into"]
            or customer["owner_user_id"]!=owner or
            not str(customer["domain"] or "").strip()):
        raise HTTPException(409,"客户身份、官网域名或负责人不符合研究条件")
    # Research is allowed before the first send. The independent draft
    # writer keeps the existing active-mail and reviewer gates intact.
    ensure_schema(conn)
    existing=conn.execute(
        """SELECT * FROM lanjing_manual_info_followup_requests
           WHERE email_id=?""",(email_id,)).fetchone()
    if existing:
        if existing["mode"]!="parallel":
            raise HTTPException(409,"该邮件已选择暂停并研究；不能静默恢复原线程")
        if existing["requested_by"]!=owner or (
            str(existing["original_recipient"]).lower()!=
            str(draft.get("to_addr") or "").strip().lower()):
            raise HTTPException(409,"原发件人或收件人已变化")
        return {"ok":True,"changed":0,"mode":"parallel",
                "held":bool(draft.get("review_held_at")),
                "customer_id":draft["customer_id"],"email_id":email_id,
                "max_contacts":existing["max_contacts"],"state":existing["state"],
                "research_requested":True,"approved":False,"sent":False}
    generic_schema(conn)
    PROCUREMENT.ensure_schema(conn)
    from datetime import datetime as DT
    from zoneinfo import ZoneInfo as ZI
    now=now_str()
    day=DT.now(ZI("Asia/Shanghai")).date()
    deadline=_deadline(day).isoformat()
    addr=str(draft["to_addr"]).strip().lower()
    conn.execute(
        """INSERT INTO lanjing_manual_info_followup_requests(
             email_id,customer_id,requested_by,original_recipient,requested_at,
             deadline_date,mode,max_contacts,state,updated_at)
           VALUES(?,?,?,?,?,?,'parallel',?,'research',?)""",
        (email_id,draft["customer_id"],owner,addr,now,deadline,count,now))
    # Reuse the same bounded procurement research scheduler and budget;
    # this is a research signal only, never a writing or sending job.
    conn.execute(
        """INSERT INTO lanjing_generic_prewrite_reviews(
             customer_id,recipient,started_at,deadline_date,
             base_research_attempts,state,updated_at)
           VALUES(?,?,?,?,?,'research',?)
           ON CONFLICT(customer_id,recipient) DO UPDATE SET
             started_at=excluded.started_at,deadline_date=excluded.deadline_date,
             base_research_attempts=excluded.base_research_attempts,
             state='research',updated_at=excluded.updated_at""",
        (draft["customer_id"],addr,day.isoformat(),deadline,
         _research_count(conn,draft["customer_id"]),now))
    before=conn.execute(
        """SELECT status,next_due_at FROM crm_procurement_research
           WHERE customer_id=?""",(draft["customer_id"],)).fetchone()
    if not before:
        conn.execute(
            """INSERT INTO crm_procurement_research(
                 customer_id,version,status,attempt_count,next_due_at,
                 created_at,updated_at)
               VALUES(?,?,'deferred',0,?,?,?)""",
            (draft["customer_id"],PROCUREMENT.VERSION,now,now,now))
        research_state="queued"
    elif before["status"]=="running":
        research_state="already_running"
    else:
        conn.execute(
            """UPDATE crm_procurement_research
               SET version=?,status='deferred',next_due_at=?,updated_at=?
               WHERE customer_id=?""",
            (PROCUREMENT.VERSION,now,now,draft["customer_id"]))
        research_state="queued"
    AUDIT.log_change(
        conn,"email_outbox",email_id,"parallel_procurement_research",
        None,"research",actor=owner,
        reason=(f"负责人从当前任意收件人发起独立采购联系人研究，最多 {count} 人；"
                "原邮件的挂起、任务、审批、时间及 RFC 线程完全不变；"
                "新联系人均需独立首封和本人审批"))
    return {"ok":True,"changed":1,"mode":"parallel",
            "held":bool(draft.get("review_held_at")),
            "email_id":email_id,"customer_id":draft["customer_id"],
            "max_contacts":count,"state":"research",
            "research_state":research_state,"research_requested":True,
            "provider_called":False,"approved":False,"sent":False}


def _verified_new_recipient(conn, customer_id: str, original: str, *,
                            skip_contact_ids=()):
    """Select a DIFFERENT evidence-backed buyer, never a guessed email/MX-only name."""
    from lanjing_generic_recipient_review import (
        _confirmed_current_named, _recipient_already_used, _verified,
        mailbox_kind,
    )
    import lanjing_contact_priority as PRIORITY
    import quickemailverification_service as QEV
    from lanjing_procurement_contact_research_service import SOURCE_PREFIX
    options=[]
    skip=set(skip_contact_ids)
    for raw in conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? AND is_do_not_send=0",
            (customer_id,)):
        c=dict(raw)
        if c["id"] in skip:
            continue
        addr=str(c.get("email") or "").strip().lower()
        if not addr or addr==original.lower() or not _verified(c):
            continue
        if not PRIORITY.cold_referral_eligible(c):
            continue
        # Reuse the established first-party/current-role standard. It admits
        # verified contacts from both the official-website research lane
        # and the independent procurement discovery lane, not just one
        # backend's exact verification-note spelling.
        named=_confirmed_current_named(c)
        # A verified *departmental buying* mailbox is a permissible P1
        # alternative, not a named human and never an outbound sales desk.
        department=(not c.get("name") and
                    c.get("role_class")=="采购" and
                    str(c.get("source") or "").startswith(SOURCE_PREFIX)
                    and str(c.get("verify_note") or "").startswith(
                        "公开名录采购部门邮箱MX技术通过")
                    and addr.split("@",1)[0].split(".",1)[0] in (
                        "purchase","purchasing","procurement","sourcing","buyer"))
        if not named and not department:
            continue
        if mailbox_kind(addr,contact=c)=="sales":
            continue
        if QEV.required():
            # Never call the writing AI to an address with unverified,
            # uncertain, catch-all or Invalid QEV status. The independent
            # MX-first QEV worker resolves a queued address asynchronously.
            proof=QEV.gate(conn,addr,customer_id=customer_id,
                           contact_id=c["id"],lane="independent_new_buyer")
            if not proof["allowed"]:
                continue
        if conn.execute(
                """SELECT 1 FROM events
                   WHERE lower(trim(COALESCE(bounce_addr,'')))=? LIMIT 1""",
                (addr,)).fetchone():
            continue
        options.append((PRIORITY.priority(c),0 if named else 1,c))
    options.sort(key=lambda x:(x[0],x[1],x[2]["id"]))
    for _priority,_department,c in options:
        if not _recipient_already_used(conn,customer_id,c["email"]):
            return c,None
    if options:
        return None,"verified_new_contact_already_in_email_history"
    return None,"no_independently_verified_new_buyer"


def _set_state(conn,email_id,state,reason,*,contact_id=None,new_email_id=None,
               counted_generation=False):
    import services as SV
    current=conn.execute(
        "SELECT state,mode,proposed_contact_id,new_email_id FROM lanjing_manual_info_followup_requests "
        "WHERE email_id=?",(email_id,)).fetchone()
    if not current:return
    stamp=now_str()
    conn.execute(
        """UPDATE lanjing_manual_info_followup_requests
           SET state=?,last_reason=?,proposed_contact_id=COALESCE(?,proposed_contact_id),
               new_email_id=COALESCE(?,new_email_id),updated_at=?,
               generation_attempts=generation_attempts+?,
               generation_last_date=CASE WHEN ?<>0 THEN substr(?,1,10)
                                         ELSE generation_last_date END
           WHERE email_id=?""",
        (state,reason,contact_id,new_email_id,stamp,
         int(counted_generation),int(counted_generation),stamp,email_id))
    if ((current["mode"]=="pause" and state in (
            "ready","generation_retry","drafted","no_contact","needs_human","closed"))
            or (current["mode"]=="parallel" and state in (
                "complete","no_contact","needs_human","closed"))):
        # Parallel mode keeps researching while some approved targets are
        # ready; close the research signal only on a terminal result.
        conn.execute(
            """UPDATE lanjing_generic_prewrite_reviews
               SET state='closed',updated_at=?
               WHERE state='research'
                 AND EXISTS(
                   SELECT 1 FROM lanjing_manual_info_followup_requests r
                   WHERE r.email_id=?
                     AND r.customer_id=lanjing_generic_prewrite_reviews.customer_id
                     AND r.original_recipient=lanjing_generic_prewrite_reviews.recipient)""",
            (stamp,email_id))
    if current["state"]!=state or new_email_id:
        SV.log_change(
            conn,"lanjing_manual_info_followup_requests",email_id,
            "state",current["state"],state,actor="lanjing_info_handoff_worker",
            reason=reason[:250]+(
                "; new_contact="+str(contact_id)+"; draft="+str(new_email_id)
                if new_email_id else ""))


def _parallel_target_failure(conn, email_id, contact_id, reason, date_now):
    """Per-recipient writing failures, independent of procurement budget."""
    conn.execute(
        """INSERT INTO lanjing_manual_info_followup_targets(
              email_id,contact_id,new_email_id,state,attempts,
              last_attempt_date,reason,updated_at)
           VALUES(?, ?,NULL,'generation_retry',1,?,?,?)
           ON CONFLICT(email_id,contact_id) DO UPDATE SET
             state='generation_retry',attempts=attempts+1,
             last_attempt_date=excluded.last_attempt_date,
             reason=excluded.reason,updated_at=excluded.updated_at""",
        (email_id,contact_id,date_now,reason[:200],now_str()))


def _parallel_targets(conn, email_id):
    return [dict(x) for x in conn.execute(
        """SELECT * FROM lanjing_manual_info_followup_targets
           WHERE email_id=? ORDER BY updated_at,contact_id""",
        (email_id,))]


def reconcile_one(conn,email_id: str,*,author=None,today=None):
    """Research result -> independently verified recipient -> NEW draft only.

    Never mutates the held info draft, its RFC thread, or an SMTP queue.
    Provider is called only after all objective recipient/identity gates.
    author is a unit-test injection returning (subject,body,'ai_provider').
    """
    import json
    import datetime as dt
    from db import IdGen
    import lanjing_initial_outreach_service as FIRST
    import lanjing_verified_research_outreach_service as COPY
    import agent_work_service as AWS
    import email_outbox_service as EOS
    import email_ai_provider as AIP
    import multi_sales_email_policy as PERSONAL
    import approval_budget_service as BUDGET
    import customer_lifecycle_service as LIFECYCLE
    import services as SV

    ensure_schema(conn)
    review=conn.execute(
        "SELECT * FROM lanjing_manual_info_followup_requests WHERE email_id=?",
        (email_id,)).fetchone()
    if not review:return {"action":"not_requested","created":False}
    review=dict(review)
    parallel=review["mode"]=="parallel"
    if review["state"] in (
            "drafted","complete","no_contact","needs_human","closed"):
        return {"action":review["state"],"created":False,
                "new_email_id":review["new_email_id"]}
    oldraw=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                        (email_id,)).fetchone()
    old=dict(oldraw) if oldraw else {}
    allowed_origin=(
        ("draft","awaiting_approval","approved","scheduled",
         "sending","sent","sent_archive_failed")
        if parallel else ("awaiting_approval","draft"))
    if (not old or old.get("status") not in allowed_origin
            or (not old.get("review_held_at") if not parallel
                else False)
            or (not parallel and (old.get("approved_at")
                or old.get("scheduled_at") or old.get("sent_at")))
            or old.get("customer_id")!=review["customer_id"]
            or str(old.get("to_addr") or "").strip().lower()!=review["original_recipient"]):
        _set_state(conn,email_id,"needs_human","original_research_thread_no_longer_eligible")
        conn.commit()
        return {"action":"needs_human","reason":"original_research_thread_no_longer_eligible","created":False}
    crow=conn.execute("SELECT * FROM customers WHERE id=?",
                      (review["customer_id"],)).fetchone()
    customer=dict(crow) if crow else {}
    if (not customer or customer.get("excluded") or customer.get("merged_into")
            or customer.get("owner_user_id")!=review["requested_by"]):
        _set_state(conn,email_id,"needs_human","company_or_owner_changed")
        conn.commit()
        return {"action":"needs_human","reason":"company_or_owner_changed","created":False}
    if conn.execute(
            """SELECT 1 FROM events WHERE customer_id=? AND direction='in'
               AND occurred_at_bj>=? LIMIT 1""",
            (review["customer_id"],review["requested_at"])).fetchone():
        _set_state(conn,email_id,"needs_human","customer_replied_since_pause")
        conn.commit()
        return {"action":"needs_human","reason":"customer_replied_since_pause","created":False}
    previous_targets=_parallel_targets(conn,email_id) if parallel else []
    completed_targets=[x for x in previous_targets if x["state"]=="drafted"
                       and x["new_email_id"]]
    if parallel and len(completed_targets)>=review["max_contacts"]:
        _set_state(conn,email_id,"complete","target_count_reached")
        conn.commit()
        return {"action":"complete","created":False,
                "draft_count":len(completed_targets)}
    day=str(today or datetime.now(ZoneInfo("Asia/Shanghai")).date())
    cooldown_ids={
        x["contact_id"] for x in previous_targets
        if x["state"]=="generation_retry" and (
            x["attempts"]>=2 or x["last_attempt_date"]==day)}
    contact,reason=_verified_new_recipient(
        conn,review["customer_id"],review["original_recipient"],
        skip_contact_ids=cooldown_ids)
    if not contact:
        from lanjing_generic_recipient_review import _completed_ai_research_count
        date_now=day
        research_exhausted=(_completed_ai_research_count(
            conn,review["customer_id"],review["requested_at"])>=2)
        if not parallel and reason=="verified_new_contact_already_in_email_history":
            _set_state(conn,email_id,"needs_human",reason)
        elif date_now>=review["deadline_date"] or research_exhausted:
            _set_state(conn,email_id,
                       "complete" if completed_targets else "no_contact",
                       "parallel_research_window_closed" if parallel else
                       "research_window_closed_without_verified_new_buyer")
        else:
            _set_state(conn,email_id,"drafted_partial" if completed_targets
                       else "research",
                       "waiting_for_additional_verified_recipients" if parallel
                       else "waiting_for_independent_procurement_contact_verification")
        conn.commit()
        current_state=conn.execute(
            "SELECT state FROM lanjing_manual_info_followup_requests "
            "WHERE email_id=?",(email_id,)).fetchone()["state"]
        return {"action":current_state,"created":False,"reason":reason,
                "draft_count":len(completed_targets)}
    try:
        sender=PERSONAL.ai_sender_context(conn,review["customer_id"])
    except Exception as exc:
        _set_state(conn,email_id,"needs_human",
                   "personal_sender_identity_unavailable_"+type(exc).__name__)
        conn.commit()
        return {"action":"needs_human",
                "reason":"personal_sender_identity_unavailable","created":False}
    if (not sender or sender["user_id"]!=review["requested_by"]
            or (old.get("mailbox_account_id") and
                sender["mailbox_account_id"]!=old["mailbox_account_id"])):
        _set_state(conn,email_id,"needs_human","personal_sender_identity_changed")
        conn.commit()
        return {"action":"needs_human","reason":"personal_sender_identity_changed","created":False}
    gate=LIFECYCLE.automatic_outreach_guard(conn,customer["id"])
    if not gate["allowed"]:
        _set_state(conn,email_id,"needs_human","lifecycle_"+str(gate.get("blocked")))
        conn.commit()
        return {"action":"needs_human","reason":"customer_lifecycle_block","created":False}
    cap=BUDGET.check(conn,"email",owner_user_id=sender["user_id"],
                     customer_id=customer["id"])
    if not cap["allowed"]:
        _set_state(conn,email_id,"ready","waiting_for_email_approval_capacity",
                   contact_id=contact["id"])
        conn.commit()
        return {"action":"capacity_wait","created":False}
    if not parallel and review["generation_attempts"]>=2:
        _set_state(conn,email_id,"needs_human","generation_attempt_limit_reached")
        conn.commit()
        return {"action":"needs_human","reason":"generation_attempt_limit","created":False}
    if not parallel and review["generation_last_date"]==day:
        return {"action":"generation_cooldown","created":False}
    if author is None and AIP.quota_wait_state("generate_initial_outreach_v1"):
        _set_state(conn,email_id,"ready","ai_provider_quota_wait",contact_id=contact["id"])
        conn.commit()
        return {"action":"provider_quota_wait","created":False}
    old_stamp=(old["content_hash"],old["review_held_at"],old["updated_at"])
    contact_stamp=(contact["verify_result"],contact["verified_at"],
                   contact["email"],contact["verify_note"])
    diagnostics={}
    if conn.in_transaction:
        conn.commit()
    try:
        subject,body,origin=(
            author(conn,customer,contact) if author else
            COPY._ai_first_touch_copy(
                conn,customer,contact,parallel_recipient=True,
                rejection_info=diagnostics))
    except Exception as exc:
        subject=body=None
        origin="provider_exception_"+type(exc).__name__
    if (origin!="ai_provider" or not subject or not body
            or str(subject).strip().lower().startswith(("re:","fw:","fwd:"))
            or FIRST.copy_errors(subject,body)):
        if parallel:
            _parallel_target_failure(conn,email_id,contact["id"],
                                     "ai_draft_rejected_"+str(origin)[:80],day)
        _set_state(conn,email_id,"generation_retry",
                   "ai_draft_rejected_"+str(origin)[:90],contact_id=contact["id"],
                   counted_generation=not parallel)
        conn.commit()
        return {"action":"generation_retry","reason":"ai_copy_or_thread_invalid",
                "created":False}
    if author is None and diagnostics.get("sender_binding")!={
            k:sender[k] for k in ("user_id","mailbox_account_id","signature_hash")}:
        if parallel:
            _parallel_target_failure(conn,email_id,contact["id"],
                                     "ai_sender_binding_invalid",day)
        _set_state(conn,email_id,"needs_human","ai_sender_binding_invalid",
                   counted_generation=not parallel)
        conn.commit()
        return {"action":"needs_human","reason":"ai_sender_binding_invalid",
                "created":False}
    if conn.in_transaction:conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        r=conn.execute(
            "SELECT * FROM lanjing_manual_info_followup_requests WHERE email_id=?",
            (email_id,)).fetchone()
        o=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                       (email_id,)).fetchone()
        person=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                            (contact["id"],customer["id"])).fetchone()
        fresh_person=dict(person) if person else {}
        fresh_sender=PERSONAL.ai_sender_context(conn,customer["id"])
        old_still_safe=bool(o and (
            (o["review_held_at"]==old["review_held_at"]
             and o["status"] in ("draft","awaiting_approval","approved",
                 "scheduled","sending","sent","sent_archive_failed")
             and str(o["to_addr"] or "").strip().lower()==review["original_recipient"]
             and o["customer_id"]==customer["id"]
             and (not old["review_held_at"] or
                  (o["content_hash"],o["updated_at"])==
                  (old["content_hash"],old["updated_at"])))
            if parallel else
            (o["content_hash"],o["review_held_at"],o["updated_at"])==old_stamp))
        fresh_customer=conn.execute(
            "SELECT excluded,merged_into,owner_user_id FROM customers WHERE id=?",
            (customer["id"],)).fetchone()
        if (not r or r["state"] not in (
                "research","verifying","ready","generation_retry",
                "drafted_partial")
                or (not parallel and r["new_email_id"]) or not old_still_safe
                or not fresh_customer or fresh_customer["excluded"]
                or fresh_customer["merged_into"]
                or fresh_customer["owner_user_id"]!=review["requested_by"]
                or (parallel and len([x for x in _parallel_targets(conn,email_id)
                       if x["state"]=="drafted" and x["new_email_id"]])>=
                    review["max_contacts"])
                or (fresh_person.get("verify_result"),fresh_person.get("verified_at"),
                    fresh_person.get("email"),fresh_person.get("verify_note"))!=contact_stamp
                or not fresh_sender or
                any(fresh_sender[k]!=sender[k] for k in
                    ("user_id","mailbox_account_id","signature_hash"))
                or (_verified_new_recipient(
                    conn,customer["id"],review["original_recipient"])[0] or {}).get("id")
                    !=contact["id"]):
            raise RuntimeError("source_recipient_or_sender_changed")
        # The company-level old info history is context only, never a
        # parent message. A fresh task isolates this recipient's follow-ups.
        tid=IdGen(conn,"tasks","TSK").next()
        stamp=now_str()
        conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,status,is_send,
                 task_type,processing_state,requires_approval,note,created_at,updated_at)
               VALUES(?,?,?,?,'waiting','B','open',0,'first_touch',
                      'awaiting_email_approval',1,?,?,?)""",
            (tid,customer["id"],"审核新采购联系人的独立首封开发信",
             stamp,
             ("原通用邮箱邮件 "+email_id+
              (" 正常继续；负责人要求并行开发多个采购联系人；" if parallel else
               " 已暂停；负责人主动请求采购联系人背调；")+
              "原客户历史用于事实参考，但新联系人是全新邮件线程。"),
             stamp,stamp))
        provider=AIP.provider_status()
        proposal={
            "subject":subject,"body":body,
            "sender_binding":(
                diagnostics.get("sender_binding")
                if author is None else {
                    k:sender[k] for k in ("user_id","mailbox_account_id",
                                           "signature_hash")}),
            "provider":{"mode":(
                provider.get("mode") if author is None else "codex"),
                        "effective_model":provider.get("effective_model")},
            "prompt_version":(
                "parallel-info-multi-buyer-v1" if parallel else
                "manual-info-recipient-handoff-v1"),
            "audit_reason":(
                "原邮件状态保持不变；并行核验新采购联系人，新首封待本人审核"
                if parallel else
                "暂停旧 info 跟进后，核验新采购联系人，独立首封待人工审批"),
            "metadata":{
                "company_id":"LANJING",
                "manual_info_followup_handoff":{
                    "mode":"parallel" if parallel else "pause",
                    "source_email_id":email_id,
                    "source_recipient":review["original_recipient"],
                    "new_contact_id":contact["id"],
                    "history_is_context_not_thread":True},
                "new_recipient_new_thread":True,
                "human_approval_required":True,
                "copy_origin":"ai_provider"}}
        made=AWS._create_email_draft(
            conn,customer,fresh_person,tid,contact["id"],
            "new_recipient",proposal,actor="lanjing_info_handoff_worker")
        if not made.get("created"):
            raise RuntimeError("draft_gate_"+str(made.get("blocked") or "unknown"))
        nid=made["outbox_id"]
        draft=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                (nid,)).fetchone())
        errors=(FIRST.approval_errors(conn,draft)+
                EOS.outbound_closing_errors(draft,conn=conn)+
                EOS.mandatory_ai_source_errors(draft,conn))
        if (errors or EOS.compute_content_hash(draft)!=draft["content_hash"]
                or draft.get("in_reply_to") or draft.get("references_json") not in (
                    None,"","[]") or draft.get("approved_at")
                or draft.get("scheduled_at") or draft.get("sent_at")
                or draft["status"]!="awaiting_approval"
                or draft.get("review_held_at")):
            raise RuntimeError("new_thread_or_approval_gate_failed:"
                               +",".join(str(x) for x in errors[:2])[:120]
                               +(":unexpected_thread" if draft.get("in_reply_to")
                                  or draft.get("references_json") not in (None,"","[]")
                                  else ":approval_or_state" if draft.get("approved_at")
                                  or draft.get("scheduled_at") or draft.get("sent_at")
                                  or draft.get("review_held_at")
                                  or draft["status"]!="awaiting_approval" else ""))
        if parallel:
            conn.execute(
                """INSERT INTO lanjing_manual_info_followup_targets(
                     email_id,contact_id,new_email_id,state,attempts,
                     last_attempt_date,reason,updated_at)
                   VALUES(?,?,?,'drafted',1,?,'new_thread_awaiting_approval',?)
                   ON CONFLICT(email_id,contact_id) DO UPDATE SET
                     new_email_id=excluded.new_email_id,state='drafted',
                     attempts=attempts+1,last_attempt_date=excluded.last_attempt_date,
                     reason=excluded.reason,updated_at=excluded.updated_at""",
                (email_id,contact["id"],nid,day,stamp))
            drafted_count=sum(x["state"]=="drafted" and bool(x["new_email_id"])
                             for x in _parallel_targets(conn,email_id))
            stage="complete" if drafted_count>=review["max_contacts"] else "drafted_partial"
        else:
            drafted_count=1
            stage="drafted"
        _set_state(conn,email_id,stage,
                   "new_contact_initial_draft_review_required",
                   contact_id=contact["id"],new_email_id=nid,
                   counted_generation=not parallel)
        SV.log_change(conn,"email_outbox",nid,"manual_contact_handoff",
                      None,email_id,actor="lanjing_info_handoff_worker",
                      reason=("同一客户，新收件人新邮件线程；原 info 线程正常继续"
                              if parallel else
                              "同一客户，新收件人新邮件线程；旧 info 草稿保持挂起")+
                      "；不继承旧批准/排程/发送")
        conn.commit()
        return {"action":stage,"created":True,"new_email_id":nid,
                "contact_id":contact["id"],"draft_count":drafted_count,
                "old_email_held":not parallel,
                "approved":False,"scheduled":False,"sent":False}
    except Exception as exc:
        conn.rollback()
        code=(str(exc)[:140] if isinstance(exc,RuntimeError)
              else type(exc).__name__)
        if parallel:
            _parallel_target_failure(conn,email_id,contact["id"],
                                     "draft_transaction_rolled_back_"+code,day)
        _set_state(conn,email_id,"generation_retry",
                   "draft_transaction_rolled_back_"+code,
                   contact_id=contact["id"],counted_generation=not parallel)
        conn.commit()
        return {"action":"generation_retry","created":False,
                "reason":code,"sent":False}


def run_background(*,limit=2,author=None):
    """Existing orchestrator lane; no separate scheduler or automatic send."""
    from db import get_conn,_running_test_process
    import company_runtime_scope as SCOPE
    if SCOPE.active_company()!="LANJING":
        return {"ok":True,"skipped":"wrong_company",
                "created":0,"sent":False}
    if author is None and _running_test_process():
        return {"ok":True,"skipped":"mock_author_required_in_tests",
                "created":0,"sent":False}
    c=get_conn()
    try:
        ensure_schema(c)
        c.commit()
        rows=c.execute(
            """SELECT email_id FROM lanjing_manual_info_followup_requests
               WHERE state IN ('research','verifying','ready','generation_retry',
                               'drafted_partial')
               ORDER BY CASE WHEN state IN ('ready','generation_retry') THEN 0 ELSE 1 END,
                        COALESCE(updated_at,requested_at),requested_at LIMIT ?""",
            (max(1,min(int(limit),3)),)).fetchall()
        outcomes=[]
        for r in rows:
            # At most two independent recipient drafts in one worker cycle,
            # never more than the owner configured cap or employee backlog.
            for _ in range(2):
                result=reconcile_one(c,r["email_id"],author=author)
                outcomes.append(result)
                if (not result.get("created") or
                        result.get("old_email_held",True)):
                    break
        return {"ok":True,"created":sum(bool(r.get("created")) for r in outcomes),
                "results":outcomes,"sent":False,"approved":False,
                "scheduled":False}
    finally:
        c.close()
