"""Bounded replacement-contact research after an authenticated permanent DSN.

Research cannot dispatch email or inherit approval from the bounced message.
Every replacement changes To, content_hash, and approval status; the resulting
email is a *new* human-review draft. All candidate addresses require exact
official-page evidence and independent syntax/MX checks.
"""
from __future__ import annotations

import datetime
import json
import os
from urllib.parse import urlparse

from db import IdGen, now_str
import crm_contact_research_service as CR
import email_ai_provider as AIP
import email_bounce_service as BOUNCE
import email_outbox_service as EOS
import emailcheck as CHECK
import luoke_business_context as LBC
import notification_service as NS
import services as SV
import email_local_hours_policy as LOCAL_HOURS

RULE_VERSION = "bounce-contact-recovery-v1"
MAX_ATTEMPTS = 2  # invariant: cannot be increased via env or AI output
COOLDOWN_HOURS = 24


def bounce_type(bounce: dict) -> str:
    """Distinguish an invalid mailbox from SMTP/DNS routing and policy errors."""
    diag = str(bounce.get("diagnostic") or "").lower()
    code = str(bounce.get("status_code") or "")
    if any(x in diag for x in (
        "spamhaus", "blocklisted", "blacklisted", "sender domain is blocked",
        "sender reputation", "domain reputation", "listed by dbl",
    )):
        return "sender_reputation"
    if BOUNCE.is_mailbox_full_bounce(bounce):
        return "recipient_mailbox_full"
    if BOUNCE.is_mx_or_routing_bounce(bounce):
        return "routing_issue"
    if BOUNCE.proven_missing_mailbox(bounce):
        return "invalid_mailbox"
    if code.startswith("5.4."):
        return "routing_issue"
    return "other_permanent"


NON_ADDRESS_FAILURES = frozenset({
    "sender_reputation",
    "other_permanent",
})

# After the two paid/bounded research rounds, reuse already stored evidence
# without another website fetch or AI Provider call. These are review/triage
# states, never sending authorization.
POST_EXHAUSTION_STATES = frozenset({
    "exhausted", "delivery_diagnosis_required",
    "contact_review_required", "historical_contact_review",
    "official_candidate_verification", "awaiting_new_evidence",
    "recovery_blocked",
})

TERMINAL_RECOVERY_STATES = frozenset({
    "closed_delivery_issue", "closed_already_contacted",
    "closed_no_channel", "closed_customer_inactive",
    "closed_unverified_contact", "closed_unrelated_contact",
    "closed_draft_failure", "completed_sent", "replacement_cancelled",
})

ACTIVE_RECOVERY_STATES = frozenset({
    "queued", "researching", "retry_due", "provider_paused",
    "draft_preparation_queued", "draft_preparing",
})


def _existing_other_outreach(conn, rec: dict, contact_ids: list[str]) -> bool:
    """A prior or newer email to a safe alternative already handed it off."""
    if not contact_ids:
        return False
    placeholders = ",".join("?" for _ in contact_ids)
    found=conn.execute(
        f"""SELECT 1 FROM email_outbox o
            JOIN contacts k ON k.customer_id=o.customer_id
              AND lower(k.email)=lower(o.to_addr)
            WHERE o.customer_id=? AND o.id<>?
              AND k.id IN ({placeholders})
              AND o.status IN ('sent','sent_archive_failed',
                 'awaiting_approval','approved','scheduled','sending','draft')
            LIMIT 1""",
        (rec["customer_id"],rec["old_outbox_id"],*contact_ids),
    ).fetchone()
    return bool(found)


def _autonomous_recovery_contact(candidates: list[dict]) -> dict | None:
    """Pick one business-appropriate recipient, never a PR/legal third party.

    Generic official email is permitted for a fresh referral request, not as
    evidence of a current buyer. The copy still passes Provider and approval
    gates. Do not use an address whose role explicitly conflicts with buyer
    introduction, or assume a historical employee is current.
    """
    def ranking(contact):
        addr=str(contact.get("email") or "").lower()
        local=addr.partition("@")[0]
        role=str(contact.get("role") or "").lower()
        irrelevant=("public affairs","public relations","media","press",
                    "legal","human resources","hr department","asuntospublicos")
        if any(x in role or x in local for x in irrelevant):
            return (100,addr)
        procurement=("purchase","purchas","procur","sourcing","compras",
                     "supply chain","supplier","vendor")
        sales=("sales","commercial","comercial","serviciosexternos",
               "external services")
        if any(x in role or x in local for x in procurement):
            return (0,addr)
        if local in ("info","contact","office","general","enquiries","hello"):
            return (20,addr)
        if any(x in role or x in local for x in sales):
            return (21,addr)
        return (5,addr)
    ordered=sorted(candidates,key=ranking)
    return ordered[0] if ordered and ranking(ordered[0])[0]<100 else None


def _may_stop_customer_for_invalid_contact(conn, rec: dict) -> bool:
    """Close a CUSTOMER only when every retained channel is demonstrably dead.

    An open task, a prior reply, a live alternative, a pending draft or a
    WhatsApp interaction protects the customer from automatic hard-stop.
    """
    c=conn.execute(
        "SELECT status,excluded,merged_into FROM customers WHERE id=?",
        (rec["customer_id"],),
    ).fetchone()
    if not c or c["excluded"] or c["merged_into"] or c["status"] in (
        "不再开发","暂停","无效联系人","已回复","样品/报价中",
    ):
        return False
    probes=[
        ("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
         (rec["customer_id"],)),
        ("""SELECT 1 FROM events WHERE customer_id=? AND direction='in'
            AND COALESCE(bounce_addr,'')='' LIMIT 1""",(rec["customer_id"],)),
        ("""SELECT 1 FROM contacts WHERE customer_id=?
            AND verify_result='通过' AND is_do_not_send=0
            AND email IS NOT NULL AND email<>'' LIMIT 1""",(rec["customer_id"],)),
        ("""SELECT 1 FROM email_outbox WHERE customer_id=? AND id<>?
            AND status IN ('sent','sent_archive_failed','approved','scheduled',
               'awaiting_approval','draft','sending') LIMIT 1""",
         (rec["customer_id"],rec["old_outbox_id"])),
        ("""SELECT 1 FROM whatsapp_outbox WHERE customer_id=?
            AND status IN ('sent','approved','scheduled','awaiting_approval',
               'draft','sending') LIMIT 1""",(rec["customer_id"],)),
    ]
    return not any(conn.execute(sql,args).fetchone() for sql,args in probes)


def _close_bounce_case(conn, rec: dict, state: str, reason: str,
                       *, stop_customer: bool = False) -> bool:
    if state not in TERMINAL_RECOVERY_STATES or not reason:
        raise ValueError("终结退信恢复必须有受控状态和明确原因")
    evidence=json.loads(rec.get("evidence_json") or "{}")
    evidence["final_disposition"]={
        "state":state, "reason":reason, "scope":"bounce_recovery",
        "customer_stopped":False, "policy":"finite_bounce_recovery_v2",
    }
    # The CRM's formal customer closure policy requires an explicit owner
    # approval. Background workers must not bypass it, even when a narrow
    # bounce case has no safe contact path. Close the CASE automatically and
    # retain an evidence-based customer-stop recommendation for normal review.
    if stop_customer and _may_stop_customer_for_invalid_contact(conn,rec):
        evidence["final_disposition"]["customer_stop_recommendation"]={
            "reason": "联系人无效",
            "note": "两轮退信联系人研究已耗尽，没有独立核验的替代邮箱，"
                    "也没有有效回复、进行中的客户任务或经确认的其他外发渠道；"
                    "建议经客户关闭审批后停止开发整个客户",
            "approval_required": True,
        }
    updated=conn.execute(
        """UPDATE email_bounce_contact_recovery
           SET state=?,next_attempt_at=NULL,last_error=?,evidence_json=?,
               updated_at=?
           WHERE id=? AND state=? AND attempts=?""",
        (state,reason[:1200],json.dumps(evidence,ensure_ascii=False),
         now_str(),rec["id"],rec["state"],rec["attempts"]),
    ).rowcount
    if updated:
        SV.log_change(
            conn,"email_bounce_contact_recovery",rec["id"],
            "autonomous_final_disposition",rec["state"],state,
            reason=reason[:700],actor="bounce_contact_recovery_worker",
        )
    return bool(updated)


def finalize_exhausted_recoveries(conn, *, limit=15) -> dict:
    """Advance or *finish* expired recoveries; no permanent review backlog.

    Worker may queue a distinct UNSENT AI draft for one verified first-party
    business contact. Otherwise finalize the case with an auditable reason.
    Never use a guessed address, borrow old approval, or reset 2/2 budget.
    """
    rows=conn.execute(
        """SELECT * FROM email_bounce_contact_recovery
           WHERE state IN ('delivery_diagnosis_required','recovery_blocked')
              OR (state IN ('exhausted','contact_review_required',
                  'historical_contact_review','official_candidate_verification',
                  'awaiting_new_evidence') AND attempts>=max_attempts)
           ORDER BY updated_at,id LIMIT ?""",
        (max(1,min(int(limit),50)),),
    ).fetchall()
    outcomes=[]
    for raw in rows:
        rec=dict(raw)
        plan=evidence_recovery_plan(conn,rec)
        case=plan["state"]
        if case=="contact_review_required":
            candidates=plan.get("candidates") or []
            ids=[x["id"] for x in candidates]
            if _existing_other_outreach(conn,rec,ids):
                target="closed_already_contacted"
                reason="替代官网邮箱已存在实际发送或待审邮件；切换到原有客户跟进，不重复发开发信"
            else:
                chosen=_autonomous_recovery_contact(candidates)
                if chosen:
                    changed=conn.execute(
                        """UPDATE email_bounce_contact_recovery
                           SET state='draft_preparation_queued',
                               recovered_contact_id=?,next_attempt_at=?,
                               last_error=NULL,updated_at=?
                           WHERE id=? AND state=? AND attempts>=max_attempts""",
                        (chosen["id"],now_str(),now_str(),rec["id"],rec["state"]),
                    ).rowcount
                    if changed:
                        SV.log_change(
                            conn,"email_bounce_contact_recovery",rec["id"],
                            "autonomous_evidence_handoff",rec["state"],
                            "draft_preparation_queued:"+chosen["id"],
                            reason="已有第一方原文+MX+未禁联；自动排队生成独立AI待审批草稿，"
                                   "人工批准前绝不发送，研究次数不变",
                            actor="bounce_contact_recovery_worker",
                        )
                        outcomes.append({"id":rec["id"],"state":"draft_preparation_queued"})
                    continue
                target="closed_unrelated_contact"
                reason="当前仅有与采购转介明显无关的官方邮箱（例如公关/媒体/法务）；不应冒发"
        elif case=="delivery_diagnosis_required":
            target="closed_delivery_issue"
            reason=plan["next_action"]+"；本次换联系人补救结案，客户不因投递故障被判定无价值"
        elif case=="recovery_blocked":
            target="closed_already_contacted"
            reason="已有后续客户联系、回复或客户状态限制："+str(plan.get("blocker") or "blocked")
        elif case=="historical_contact_review":
            target="closed_unverified_contact"
            reason="只找到历史联系人/名片，缺少当前官方身份或邮箱来源的独立证据，禁止推测"
        elif case=="official_candidate_verification":
            target="closed_unverified_contact"
            reason="官网候选邮箱尚未完成独立核验或处于禁发；两轮结束，不能继续猜测地址"
        else:
            target="closed_no_channel"
            reason="两轮官网/AI联系人研究耗尽；无可安全启用的新官方邮箱，本次退信补救结束"
        stop=(target=="closed_no_channel" and plan["bounce_cause"]=="invalid_mailbox")
        if _close_bounce_case(conn,rec,target,reason,stop_customer=stop):
            outcomes.append({"id":rec["id"],"state":target})
    return {"examined":len(rows),"outcomes":outcomes,
            "research_attempts_reset":False,"sent":False}


def replacement_delivery_plan(conn, rec: dict) -> dict | None:
    """Mirror the actual linked outbox state; never infer delivery from a draft."""
    draft_id = str(rec.get("replacement_draft_id") or "").strip()
    if not draft_id:
        return None
    row = conn.execute(
        "SELECT status,approval_status,sent_at FROM email_outbox WHERE id=?",
        (draft_id,),
    ).fetchone()
    if not row:
        return {"state": "draft_delivery_attention",
                "next_action": "关联的新邮件记录缺失；需核实邮件实际状态，禁止重发"}
    draft = dict(row)
    status = str(draft.get("status") or "")
    approval = str(draft.get("approval_status") or "")
    if status in ("sent", "sent_archive_failed") and draft.get("sent_at"):
        detail = ("发送已记录，但 Sent 归档仍需确认"
                  if status == "sent_archive_failed" else "已记录实际发送")
        return {"state": "completed_sent",
                "next_action": "替代邮件 "+draft_id+"："+detail+"；后续按实际发送日期及回复节奏跟进，禁止再次作为待审稿"}
    if status in ("approved", "scheduled", "sending"):
        return {"state": "approved_waiting_send",
                "next_action": "替代邮件 "+draft_id+" 已批准或进入投递流程；等待实际投递结果，不要创建第二封"}
    if status in ("awaiting_approval", "draft") and approval in (
        "", "awaiting_approval", "draft"
    ):
        return {"state": "awaiting_approval",
                "next_action": "替代邮件 "+draft_id+" 等待当前版本人工审批；批准并不等于发送"}
    if status in ("cancelled", "revoked"):
        return {"state": "replacement_cancelled",
                "next_action": "替代邮件已取消或撤销；保留旧退信和审计，先核对历史后决定后续渠道"}
    return {"state": "draft_delivery_attention",
            "next_action": "关联邮件 "+draft_id+" 的当前投递/审批状态无法确认；禁止盲目重发"}


def evidence_recovery_plan(conn, rec: dict, *, bounce: dict | None = None) -> dict:
    """Build a live, evidence-only recovery plan for a spent search budget.

    Use current contacts, prior bounces and the original send/reply gates.
    A valid MX, a historical exhibition card or a generic department address
    never becomes a buyer or an approved recipient on its own.
    """
    if bounce is None:
        raw = conn.execute(
            "SELECT * FROM email_bounces WHERE id=?", (rec["bounce_id"],)
        ).fetchone()
        bounce = dict(raw) if raw else {}
    kind = bounce_type(bounce)
    base = {"bounce_cause": kind, "source": "stored_crm_evidence",
            "research_attempts_unchanged": True, "send_authorized": False,
            "contact_ids": [], "next_action": ""}
    if rec.get("state") in TERMINAL_RECOVERY_STATES and not rec.get("replacement_draft_id"):
        try:
            final=json.loads(rec.get("evidence_json") or "{}").get("final_disposition") or {}
        except (ValueError,TypeError):
            final={}
        return {**base,"state":rec["state"],
                "next_action":str(final.get("reason") or rec.get("last_error") or "本次退信补救已结案"),
                "customer_stopped":bool(final.get("customer_stopped"))}
    real_delivery = replacement_delivery_plan(conn, rec)
    if real_delivery:
        return {**base, **real_delivery}
    if rec.get("state") == "awaiting_approval":
        return {**base, "state": "awaiting_approval",
                "next_action": "新收件人草稿等待人工审批，不能沿用旧邮件批准"}
    if rec.get("state") in ("draft_preparation_queued", "draft_preparing"):
        return {**base, "state": rec["state"],
                "next_action": "已选定原有核验联系人；CRM Worker 正准备全新待审批邮件，不会自动发送"}
    if rec.get("state") == "draft_preparation_failed":
        return {**base, "state": rec["state"],
                "next_action": "生成新草稿未取得确定成功结果；检查发件箱及待审批记录后才能人工再次请求"}
    if kind in NON_ADDRESS_FAILURES:
        next_steps = {
            "sender_reputation": "先处理澜晶发件域名信誉或黑名单，核验投递链路；禁止直接重发",
            "routing_issue": "先排查对方域名 MX/路由循环，禁止直接重发或换地址试发",
            "recipient_mailbox_full": "收件邮箱已满，不代表地址不存在；待收件方恢复容量后重新评估，禁止直接重发",
            "other_permanent": "先确认退信的实际责任和投递错误，不宜推断联系人邮箱不存在",
        }
        return {**base, "state": "delivery_diagnosis_required",
                "next_action": next_steps[kind]}
    customer, stop = _eligible_customer(conn, rec)
    if stop:
        return {**base, "state": "recovery_blocked",
                "blocker": stop,
                "next_action": "客户状态/新邮件/回复阻止再次开发；核实历史后才可继续"}
    domain = CR._host(customer.get("domain")) if customer else ""
    bounced = {
        str(r["recipient"] or "").lower()
        for r in conn.execute(
            "SELECT recipient FROM email_bounces WHERE customer_id=?",
            (rec["customer_id"],)
        )
    }
    verified_official, verified_historical, pending_official = [], [], []
    for raw in conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? ORDER BY id",
        (rec["customer_id"],)
    ).fetchall():
        contact = dict(raw)
        email = str(contact.get("email") or "").strip().lower()
        if not email or email in bounced or email == str(rec.get("old_email") or "").lower():
            continue
        if str(contact.get("email_status") or "").lower() == "bounce":
            continue
        if not CHECK.check(email, check_mx=False).get("syntax_ok"):
            continue
        source = str(contact.get("source") or "")
        official = source.startswith("Agent官网研究:https://")
        official_url = source.partition(":")[2] if official else ""
        official_host = CR._host(official_url)
        # A web designer's unrelated address in an official site's footer
        # must not become a substitute company recipient.
        if official and (
            not domain or not official_host or
            not (official_host == domain or official_host.endswith("." + domain))
        ):
            official = False
        first_party_quote = (
            official and email in str(contact.get("notes") or "").lower()
        )
        accepted = (
            contact.get("verify_result") == "通过"
            and contact.get("email_mx") == 1
            and contact.get("verified_at") is not None
            and not contact.get("is_do_not_send")
        )
        if accepted and first_party_quote:
            verified_official.append({
                "id": contact["id"], "email": email,
                "name": str(contact.get("name") or "")[:120],
                "role": str(contact.get("role") or "")[:120],
                "source_url": official_url,
                "verified_at": str(contact["verified_at"])[:30],
            })
        elif accepted:
            verified_historical.append(contact["id"])
        elif (official and first_party_quote
              and contact.get("verify_result") == "待核验"
              and BOUNCE.can_release_general_verification_dnd(contact)
              and email.rsplit("@", 1)[-1] == domain):
            pending_official.append(contact["id"])
    if verified_official:
        return {**base, "state": "contact_review_required",
                "contact_ids": [x["id"] for x in verified_official[:8]],
                "candidates": verified_official[:8],
                "next_action": "已复用官网原文及独立核验的联系人；核查采购角色、近期联络和历史限制后走全新待审批稿，禁止自动重发"}
    if verified_historical:
        return {**base, "state": "historical_contact_review",
                "contact_ids": verified_historical[:8],
                "next_action": "发现其他已核验邮箱，但缺少可复用的当前官网原文或任职证据；先复核来源和角色"}
    if pending_official:
        return {**base, "state": "official_candidate_verification",
                "contact_ids": pending_official[:8],
                "next_action": "已有官网联系人候选，仍须独立核验邮箱/MX和禁联限制；不能凭官网出现地址就直接发送"}
    return {**base, "state": "awaiting_new_evidence",
            "next_action": "已有证据没有合格替代联系人；保留两次研究结果，等待 CRM 其他正常研究获得新官网证据后自动复评"}


def reconcile_exhausted_evidence(conn, *, limit=30) -> dict:
    """Bounded autonomous evidence-only recovery, no research-budget reset.

    Runs on the existing CRM background worker. Reassesses when another
    legitimate workflow adds new contact evidence. Only the recovery state
    changes; contacts, suppression, drafts, tasks and send queue do not.
    """
    records = conn.execute(
        """SELECT * FROM email_bounce_contact_recovery
           WHERE state IN ('exhausted','delivery_diagnosis_required',
             'contact_review_required','historical_contact_review',
             'official_candidate_verification','awaiting_new_evidence',
             'recovery_blocked')
           ORDER BY updated_at,id LIMIT ?""",
        (max(1, min(int(limit), 100)),),
    ).fetchall()
    changed = []
    for raw in records:
        row = dict(raw)
        if int(row.get("attempts") or 0) < MAX_ATTEMPTS and row["state"] == "exhausted":
            continue
        plan = evidence_recovery_plan(conn, row)
        target = plan["state"]
        if target == row["state"]:
            continue
        updated = conn.execute(
            """UPDATE email_bounce_contact_recovery
               SET state=?,next_attempt_at=NULL,updated_at=?
               WHERE id=? AND state=? AND attempts=?""",
            (target, now_str(), row["id"], row["state"], row["attempts"]),
        ).rowcount
        if updated:
            SV.log_change(
                conn, "email_bounce_contact_recovery", row["id"],
                "post_exhaustion_evidence_route", row["state"], target,
                reason="仅复用CRM现存证据自动分流，不刷新AI次数、不解除禁发、"
                       "不生成草稿及不执行外发；完整退信证据仍保留",
                actor="bounce_contact_recovery_worker",
            )
            changed.append({"id": row["id"], "state": target})
    return {"reviewed": len(records), "changed": changed,
            "provider_calls": 0, "research_attempts_reset": False,
            "outbound_created": 0}


def reconcile_replacement_delivery(conn, *, limit=30) -> dict:
    """Settle stale replacement states from existing outbox only, no resend."""
    rows = conn.execute(
        """SELECT * FROM email_bounce_contact_recovery
           WHERE replacement_draft_id IS NOT NULL
           ORDER BY updated_at,id LIMIT ?""",
        (max(1,min(int(limit),100)),),
    ).fetchall()
    changed = []
    for raw in rows:
        rec = dict(raw)
        plan = replacement_delivery_plan(conn, rec)
        if not plan or plan["state"] == rec["state"]:
            continue
        target = plan["state"]
        count = conn.execute(
            """UPDATE email_bounce_contact_recovery
               SET state=?,next_attempt_at=NULL,updated_at=?
               WHERE id=? AND state=? AND replacement_draft_id=?""",
            (target,now_str(),rec["id"],rec["state"],rec["replacement_draft_id"]),
        ).rowcount
        if count:
            SV.log_change(
                conn,"email_bounce_contact_recovery",rec["id"],
                "linked_outbox_status_sync",rec["state"],target,
                reason="以已关联的正式邮件投递/审批记录修正退信恢复状态；"
                       "仅更新显示与审计，绝不重新生成/批准/发送",
                actor="bounce_contact_recovery_worker",
            )
            changed.append({"id":rec["id"],"state":target})
    return {"reviewed":len(rows),"changed":changed,"sent":False}


def queue_reviewed_contact_draft(conn, recovery_id: str, contact_id: str) -> dict:
    """Explicit owner choice of a prior *verified official* recipient.

    This action only queues work. It does not call the Provider, approve,
    schedule or send. It does not grant a third AI contact-research attempt.
    """
    raw = conn.execute(
        "SELECT * FROM email_bounce_contact_recovery WHERE id=?",
        (str(recovery_id),),
    ).fetchone()
    if not raw:
        raise ValueError("退信恢复记录不存在")
    rec = dict(raw)
    if rec["state"] not in ("exhausted", "contact_review_required") or (
        int(rec["attempts"] or 0) < MAX_ATTEMPTS
    ):
        raise ValueError("当前未处于可复核旧官网联系人状态")
    plan = evidence_recovery_plan(conn, rec)
    if (plan["state"] != "contact_review_required"
            or contact_id not in plan["contact_ids"]):
        raise ValueError("联系人官网原文/MX/禁发条件不满足")
    updated = conn.execute(
        """UPDATE email_bounce_contact_recovery
           SET state='draft_preparation_queued',recovered_contact_id=?,
               next_attempt_at=?,updated_at=?
           WHERE id=? AND state IN ('exhausted','contact_review_required')
             AND attempts>=?""",
        (contact_id, now_str(), now_str(), recovery_id, MAX_ATTEMPTS),
    ).rowcount
    if not updated:
        raise ValueError("状态已更新，请刷新后重试")
    SV.log_change(
        conn, "email_bounce_contact_recovery", recovery_id,
        "stored_recipient_human_selection", "contact_review_required",
        contact_id, reason="用户仅确认使用已有官网验证联系人准备全新AI待审稿；"
        "没有批准或发送，不重新研究或解除原退信地址禁发",
        actor="crm_operator",
    )
    return {"ok": True, "state": "draft_preparation_queued",
            "recovery_id": recovery_id, "contact_id": contact_id,
            "attempts_reset": False, "sent": False, "approved": False}


def prepare_queued_review_draft(conn, rec: dict) -> dict:
    """Worker prepares one new human-review draft from already proven contact.

    Claim durably before the potentially expensive writing Provider call.
    Unknown/failed results are NOT blindly retried or sent. All existing
    recipient, customer, do-not-contact, MX and local-hours gates apply.
    """
    rec = dict(rec)
    cid = str(rec.get("recovered_contact_id") or "")
    plan = evidence_recovery_plan(
        conn, {**rec, "state": "contact_review_required"}
    )
    if plan["state"] != "contact_review_required" or cid not in plan["contact_ids"]:
        conn.execute(
            """UPDATE email_bounce_contact_recovery
               SET state='recovery_blocked',next_attempt_at=NULL,
                   last_error='stored_contact_no_longer_eligible',updated_at=?
               WHERE id=? AND state='draft_preparation_queued'""",
            (now_str(),rec["id"]),
        )
        return {"state": "recovery_blocked", "sent": False}
    claimed = conn.execute(
        """UPDATE email_bounce_contact_recovery
           SET state='draft_preparing',next_attempt_at=NULL,updated_at=?
           WHERE id=? AND state='draft_preparation_queued'""",
        (now_str(),rec["id"]),
    ).rowcount
    if not claimed:
        return {"state": "skipped", "sent": False}
    conn.commit()
    try:
        contact = dict(conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (cid,rec["customer_id"]),
        ).fetchone())
        if CHECK.check(contact["email"], check_mx=True).get("result") != "通过":
            raise ValueError("新收件人邮箱未通过本次独立MX核验")
        # Recheck restrictions after the Provider work, in addition to the
        # draft creation function's own duplicate/newer-outreach checks.
        draft_id = _create_replacement_draft(conn, rec, contact, "invalid_mailbox")
        existing = json.loads(rec.get("evidence_json") or "{}")
        _finish(conn,rec["id"],"awaiting_approval",
                evidence={**existing, "stored_official_contact_id":cid,
                          "selection": "operator_reviewed_existing_evidence",
                          "research_attempts_unchanged": True},
                contact_id=cid,draft_id=draft_id)
        SV.log_change(
            conn,"email_bounce_contact_recovery",rec["id"],
            "stored_recipient_draft_prepared",cid,draft_id,
            reason="CRM Worker 使用旧官网已核验联系人生成全新人工待审稿；"
                   "原邮件禁发和旧审批不继承，未发送",
            actor="bounce_contact_recovery_worker",
        )
        conn.commit()
        return {"state": "awaiting_approval", "draft_id": draft_id,
                "sent": False, "attempts_reset": False}
    except AIP.ProviderQuotaError:
        conn.rollback()
        conn.execute(
            """UPDATE email_bounce_contact_recovery
               SET state='draft_preparation_queued',next_attempt_at=?,updated_at=?
               WHERE id=? AND state='draft_preparing'""",
            (rec.get("next_attempt_at"),now_str(),rec["id"]),
        )
        conn.commit()
        return {"state":"provider_quota_wait","sent":False,"attempt_consumed":False}
    except Exception as exc:
        conn.rollback()
        conn.execute(
            """UPDATE email_bounce_contact_recovery
               SET state='draft_preparation_failed',next_attempt_at=NULL,
                   last_error=?,updated_at=?
               WHERE id=? AND state='draft_preparing'""",
            ("stored_contact_draft_failed:" + str(exc)[:450],
             now_str(),rec["id"]),
        )
        conn.commit()
        return {"state": "draft_preparation_failed", "sent": False,
                "error": type(exc).__name__}


def provider_quota_error(error: str) -> bool:
    text = str(error or "").lower()
    return any(x in text for x in (
        "usage limit", "quota exceeded", "billing limit",
        "insufficient quota", "upgrade to pro",
    ))


def seed(conn) -> dict:
    """Idempotently create at most one recovery per real, uniquely matched DSN."""
    created = []
    for raw in conn.execute(
        """SELECT b.* FROM email_bounces b
           WHERE b.customer_id IS NOT NULL AND b.outbox_id IS NOT NULL
             AND b.match_status IN ('applied','contact_only')
           ORDER BY b.bounced_at,b.id"""
    ).fetchall():
        b = dict(raw)
        if conn.execute("SELECT 1 FROM email_bounce_contact_recovery WHERE bounce_id=?",
                        (b["id"],)).fetchone():
            continue
        # Maximum two AI attempts across every bounce for the same customer.
        total = conn.execute(
            "SELECT COALESCE(SUM(attempts),0) FROM email_bounce_contact_recovery WHERE customer_id=?",
            (b["customer_id"],),
        ).fetchone()[0]
        failure_class = bounce_type(b)
        # Do not waste contact-replacement attempts on sender reputation,
        # capacity or routing errors. No automatic resend is authorized.
        state = ("delivery_diagnosis_required" if failure_class in NON_ADDRESS_FAILURES
                 else "exhausted" if total >= MAX_ATTEMPTS else "queued")
        from database_access import sql_for
        when = now_str()
        conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO email_bounce_contact_recovery
                   (id,bounce_id,customer_id,old_outbox_id,old_email,state,
                    attempts,max_attempts,next_attempt_at,evidence_json,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                pg="""INSERT INTO email_bounce_contact_recovery
                   (id,bounce_id,customer_id,old_outbox_id,old_email,state,
                    attempts,max_attempts,next_attempt_at,evidence_json,created_at,updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT DO NOTHING""",
            ),
            ("BCR-" + b["id"][4:], b["id"], b["customer_id"], b["outbox_id"],
             str(b["recipient"] or "").lower(), state, 0, MAX_ATTEMPTS,
             when if state == "queued" else None,
             json.dumps({"bounce_type": bounce_type(b), "rule": RULE_VERSION}),
             when, when),
        )
        created.append(b["id"])
    return {"created": len(created), "bounce_ids": created}


def _allowed_candidate(raw: dict, evidence: list[dict], blocked: set[str], domain: str) -> dict | None:
    email = str(raw.get("email") or "").strip().lower()
    url = str(raw.get("source_url") or "").strip()
    quote = " ".join(str(raw.get("evidence_quote") or "").split())
    if email in blocked or not CHECK.check(email, check_mx=False)["syntax_ok"] or not quote:
        return None
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    company_host = CR._host(domain)
    if not company_host or not host or not (
        host == company_host or host.endswith("." + company_host)
    ):
        return None
    for page in evidence:
        if str(page.get("source_url") or "").rstrip("/") != url.rstrip("/"):
            continue
        excerpt = " ".join(str(page.get("excerpt") or "").split())
        if email not in excerpt.lower():
            continue
        quote_ok = (quote.lower() in excerpt.lower() and email in quote.lower()) or (email in excerpt.lower())
        if not quote_ok:
            continue
        mx = CHECK.check(email, check_mx=True)
        # Distinguish transient DNS/MX timeout from explicit invalid MX.
        if mx.get("result") != "通过" and mx.get("mx_status") not in ("timeout", "temp_error", "dns_timeout"):
            return None
        title_l = str(raw.get("job_title") or "").lower()
        role_type = (
            "procurement" if any(x in title_l for x in (
                "purchas", "procur", "sourc", "supply", "buyer", "compras", "achat", "acquisti", "采购", "구매"))
            else "technical" if any(x in title_l for x in ("r&d", "technical", "tech", "engineer", "quality", "qc", "lab", "技术", "研发"))
            else "management" if any(x in title_l for x in ("director", "ceo", "president", "owner", "managing", "general manager", "vp"))
            else "unknown"
        )
        return {
            "email": email, "name": str(raw.get("name") or "").strip()[:120],
            "job_title": str(raw.get("job_title") or "").strip()[:160],
            "source_url": url, "source_text": quote,
            "source_type": "company_contact_page", "verification_status": "accepted",
            "role_type": role_type,
            "confidence": 0.9, "role_reason": quote,
            "_mx_checked": mx.get("result") == "通过",
        }
    return None


def _blocked_addresses(conn, customer_id: str, old_email: str) -> set[str]:
    blocked = {old_email.lower()}
    blocked.update(
        str(r["recipient"] or "").lower()
        for r in conn.execute("SELECT recipient FROM email_bounces WHERE customer_id=?", (customer_id,))
    )
    blocked.update(
        str(r["email"] or "").lower()
        for r in conn.execute(
            "SELECT email FROM contacts WHERE customer_id=? AND (is_do_not_send=1 OR email_status='bounce')",
            (customer_id,),
        ) if r["email"]
    )
    return blocked


def _eligible_customer(conn, record: dict) -> tuple[dict | None, str | None]:
    fetched = conn.execute("SELECT * FROM customers WHERE id=?", (record["customer_id"],)).fetchone()
    if not fetched:
        return None, "customer_missing"
    customer = dict(fetched)
    if customer.get("excluded") or customer.get("merged_into"):
        return None, "customer_excluded_or_merged"
    original = conn.execute("SELECT * FROM email_outbox WHERE id=?", (record["old_outbox_id"],)).fetchone()
    if not original or original["status"] not in ("sent", "sent_archive_failed"):
        return None, "original_not_confirmed_sent"
    if conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=? AND id<>?
           AND COALESCE(created_at,'')>=COALESCE(?,'')
           AND status IN ('sent','sent_archive_failed','scheduled','sending',
                          'approved','awaiting_approval','draft') LIMIT 1""",
        (record["customer_id"], record["old_outbox_id"], original["created_at"]),
    ).fetchone():
        return None, "customer_has_newer_outreach"
    # Never send another cold development email after an actual human reply.
    if conn.execute(
        """SELECT 1 FROM events WHERE customer_id=? AND direction='in'
           AND channel='email' AND COALESCE(bounce_addr,'')='' LIMIT 1""",
        (record["customer_id"],),
    ).fetchone():
        return None, "customer_already_replied"
    return customer, None


def _create_replacement_draft(conn, rec: dict, contact: dict, kind: str) -> str:
    old = dict(conn.execute(
        "SELECT * FROM email_outbox WHERE id=?", (rec["old_outbox_id"],)
    ).fetchone())
    customer_id = rec["customer_id"]
    addr = str(contact.get("email") or "").strip().lower()
    if addr == rec["old_email"] or not addr:
        raise ValueError("bounce address cannot be reused")
    if conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=?
           AND lower(to_addr)=? AND status IN ('sent','sent_archive_failed','scheduled','sending',
                                               'approved','awaiting_approval','draft') LIMIT 1""",
        (customer_id, addr),
    ).fetchone():
        raise ValueError("new address already has outbound history or a pending draft")
    if old.get("reply_to_inbound_id") or not old.get("body_text"):
        raise ValueError("only normal initial development mail can be replaced")
    # New recipient: AI-authored new review only, never the old template.
    customer=conn.execute("SELECT * FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not customer:
        raise ValueError("客户身份缺失，禁止创建退信恢复开发邮件")
    sender=None
    mailbox=None
    import multi_sales_email_policy as PERSONAL
    personal_enabled=(LBC.PUBLIC_BRAND=="lanjing"
        and (PERSONAL.native_employee_drafts_enabled()
             or PERSONAL.multi_mode_enabled()))
    if personal_enabled:
        # A bounced Iris message must never be copied into an Alex/global
        # approval queue. Freeze the CUSTOMER OWNER before requesting copy,
        # independent of optional legacy M2/4192 environment switches.
        import multi_sales_mailbox as MAIL
        sender=PERSONAL.ai_sender_context(conn,customer_id)
        if not sender or sender["user_id"]!=old.get("sales_owner_user_id"):
            raise ValueError("bounce_recovery_sender_owner_not_verified")
        mailbox=MAIL.bound_employee_identity_mailbox(
            conn,sender["user_id"],sender["mailbox_account_id"])
    cust_dict = dict(customer)
    timing = LOCAL_HOURS.next_plan(
        cust_dict, conn=conn, owner_user_id=cust_dict.get("owner_user_id"),
        defer_on_collision_error=True,
    )
    authoring={"subject":old["subject"],"body_text":old["body_text"],
               "body_html":old["body_html"],"ai_mode":old.get("ai_provider"),
               "ai_model":old.get("ai_model")}
    if LBC.PUBLIC_BRAND=="lanjing":
        from lanjing_verified_research_outreach_service import _ai_first_touch_copy
        if AIP.quota_wait_state("generate_initial_outreach_v1"):
            raise AIP.ProviderQuotaError("provider_quota_wait")
        if not AIP.provider_status().get("callable"):
            raise ValueError("AI Provider不可用，禁止退信换址模板邮件")
        copy_diagnostics={}
        subject,body,copy_origin=_ai_first_touch_copy(
            conn,dict(customer),contact,rejection_info=copy_diagnostics)
        if copy_origin=="provider_quota_wait":
            raise AIP.ProviderQuotaError("provider_quota_wait")
        if copy_origin!="ai_provider":
            raise ValueError("AI新收件人文案未通过校验，等待Provider重试")
        if personal_enabled and copy_diagnostics.get("sender_binding") != {
                k:sender[k] for k in ("user_id","mailbox_account_id","signature_hash")}:
            raise ValueError("bounce_recovery_provider_sender_snapshot_mismatch")
        from multi_sales_sender_claim_guard import wrong_employee_claim
        if personal_enabled and wrong_employee_claim(
                body,sender["sender_display_name"]):
            raise ValueError("bounce_recovery_ai_claims_wrong_employee")
        body=LBC.ensure_email_signature(
            body,sender["signature"]["signature_text"] if sender else None)
        authoring={"subject":subject,"body_text":body,
                   "body_html":LBC.ensure_email_html_signature(
                       body,sender["signature"]["signature_text"] if sender else None,
                       sender["signature"]["signature_html"] if sender else None),
                   "ai_mode":AIP.current_mode(),"ai_model":AIP.current_model()}
    # Provider writing may take a while; re-evaluate actual replies, newer
    # outreach and customer suppression immediately before inserting a draft.
    _, stale_reason = _eligible_customer(conn, rec)
    if stale_reason:
        raise ValueError("客户联系状态已变化，禁止重复新稿：" + stale_reason)
    new = {
        "to_addr": addr, "cc": "", "subject": authoring["subject"],
        "body_text": authoring["body_text"], "body_html": authoring["body_html"],
        "attachments_json": "[]", "send_at_beijing": timing["send_at_beijing"],
        "in_reply_to": None, "references_json": "[]",
    }
    final_slot = SV.finalize_outbox_schedule_slot(
        conn,
        country=cust_dict.get("country"),
        tz=cust_dict.get("tz"),
        send_at_beijing=timing.get("send_at_beijing"),
        mailbox_account_id=sender["mailbox_account_id"] if sender else None,
        owner_user_id=(sender["user_id"] if sender else None) or cust_dict.get("owner_user_id"),
        is_reply=False,
        is_manual=False,
    )
    if final_slot.get("collision_retry_needed"):
        timing = {**timing, "send_at_beijing": None, "send_local": None}
        new["send_at_beijing"] = None
    elif final_slot.get("send_at_beijing") != timing.get("send_at_beijing"):
        timing = {
            **timing,
            "send_at_beijing": final_slot.get("send_at_beijing"),
            "send_local": final_slot.get("send_local") or timing.get("send_local"),
        }
        new["send_at_beijing"] = timing["send_at_beijing"]
    new["content_hash"] = EOS.compute_content_hash(new)
    email_id = IdGen(conn, "email_outbox", "EML").next()
    now = now_str()
    metadata = {
        "workflow": "bounce_replacement_contact",
        "prior_email_id": old["id"], "bounce_id": rec["bounce_id"],
        "contact_recovery_id": rec["id"], "bounce_type": kind,
        "requires_fresh_recipient_approval": True,
        "routing_issue_requires_human_mail_diagnosis": kind == "routing_issue",
        "rule": RULE_VERSION,
        "local_send_policy": LOCAL_HOURS.POLICY,
        "local_timezone": timing["tz"],
        "planned_client_local": timing["send_local"],
        **(
            {
                "schedule_collision_retry_needed": True,
                "schedule_collision_error": final_slot.get("collision_error"),
                "local_send_reason": "collision_check_retry_needed",
            }
            if final_slot.get("collision_retry_needed")
            else {}
        ),
        "dispatch_authorized": False,
        "copy_origin":"ai_provider" if LBC.PUBLIC_BRAND=="lanjing" else
                      "original_copy_for_non_lanjing",
        "ai_provider_required":LBC.PUBLIC_BRAND=="lanjing",
        "sender_binding":({k:sender[k] for k in
            ("user_id","mailbox_account_id","signature_hash")}
            if sender else None),
        "buyer_product_decision":(
            copy_diagnostics.get("buyer_product_decision")
            if LBC.PUBLIC_BRAND=="lanjing" else None),
        "buyer_product_provider_strategy":(
            copy_diagnostics.get("buyer_product_provider_strategy")
            if LBC.PUBLIC_BRAND=="lanjing" else None),
    }
    conn.execute(
        """INSERT INTO email_outbox(
             id,customer_id,contact_id,to_addr,cc,subject,body_text,body_html,
             attachments_json,send_at_beijing,status,approval_status,content_hash,
             ai_metadata_json,ai_provider,ai_model,created_at,updated_at,
             sales_owner_user_id,mailbox_account_id,sender_identity_hash,
             signature_snapshot_hash
           ) VALUES(?,?,?,?,?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?,?,?,?,?,?,?,?)""",
        (email_id, customer_id, contact["id"], addr, new["cc"], new["subject"],
         new["body_text"], new["body_html"], "[]", timing["send_at_beijing"], new["content_hash"],
         json.dumps(metadata, ensure_ascii=False),
          authoring["ai_mode"],authoring["ai_model"],now,now,
          sender["user_id"] if sender else None,
          sender["mailbox_account_id"] if sender else None,
          MAIL.sender_snapshot_hash(mailbox) if mailbox else None,
          sender["signature_hash"] if sender else None),
    )
    import multi_sales_email_policy as MULTI_EMAIL
    if sender:
        verified=dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone())
        # Creating a review-only draft must not require SMTP readiness.
        # Verify the immutable identity/signature now; approval and physical
        # dispatch independently enforce the stricter transport readiness.
        assert verified["sales_owner_user_id"]==sender["user_id"]
        assert verified["mailbox_account_id"]==sender["mailbox_account_id"]
        assert verified["sender_identity_hash"]==MAIL.sender_snapshot_hash(mailbox)
        assert verified["signature_snapshot_hash"]==sender["signature_hash"]
        assert sender["signature"]["signature_text"] in verified["body_text"]
        assert sender["signature"]["signature_html"] in verified["body_html"]
        assert EOS.compute_content_hash(verified)==verified["content_hash"]
    else:
        MULTI_EMAIL.freeze_new_draft(conn, email_id)
    SV.log_change(
        conn, "email_outbox", email_id, "created", None, "awaiting_approval",
        reason=f"退信联系人恢复：原邮件 {old['id']}，新邮箱 {addr}；原审批作废，必须人工预览新To后批准",
        actor="bounce_contact_recovery",
    )
    return email_id


def _finish(conn, row_id: str, state: str, *, evidence: dict | None = None,
            error: str | None = None, contact_id: str | None = None,
            draft_id: str | None = None, next_at: str | None = None) -> None:
    conn.execute(
        """UPDATE email_bounce_contact_recovery
           SET state=?,next_attempt_at=?,evidence_json=?,last_error=?,
               recovered_contact_id=COALESCE(?,recovered_contact_id),
               replacement_draft_id=COALESCE(?,replacement_draft_id),updated_at=?
           WHERE id=?""",
        (state, next_at, json.dumps(evidence or {}, ensure_ascii=False),
         str(error or "")[:1200] or None, contact_id, draft_id, now_str(), row_id),
    )


def work_once(conn, record: dict, *, research_fn=None, provider_fn=None) -> dict:
    """Exactly one research pass; external provider runs outside any write txn."""
    rec = dict(record)
    bounce_row = conn.execute(
        "SELECT * FROM email_bounces WHERE id=?", (rec["bounce_id"],)
    ).fetchone()
    kind = bounce_type(dict(bounce_row)) if bounce_row else "other_permanent"
    if kind in NON_ADDRESS_FAILURES:
        _finish(conn, rec["id"], "delivery_diagnosis_required",
                error="non_mailbox_failure:"+kind,
                evidence={"bounce_type":kind, "rule":RULE_VERSION})
        return {"id":rec["id"],"state":"delivery_diagnosis_required",
                "reason":kind,"attempt_consumed":False}
    customer, stop = _eligible_customer(conn, rec)
    if stop:
        _finish(conn, rec["id"], "blocked", error=stop)
        return {"id": rec["id"], "state": "blocked", "reason": stop}
    if int(rec["attempts"] or 0) >= MAX_ATTEMPTS:
        _finish(conn, rec["id"], "exhausted", error="hard_attempt_cap")
        return {"id": rec["id"], "state": "exhausted"}
    global_attempts = conn.execute(
        "SELECT COALESCE(SUM(attempts),0) FROM email_bounce_contact_recovery WHERE customer_id=?",
        (rec["customer_id"],),
    ).fetchone()[0]
    if global_attempts >= MAX_ATTEMPTS:
        _finish(conn, rec["id"], "exhausted", error="customer_global_attempt_cap")
        return {"id": rec["id"], "state": "exhausted"}
    if not customer.get("domain"):
        _finish(conn, rec["id"], "blocked", error="no_official_domain")
        return {"id": rec["id"], "state": "blocked"}
    if provider_fn is None and (not AIP.provider_enabled() or AIP.current_mode() in {"disabled", "off", "none", ""}):
        _finish(conn, rec["id"], "provider_paused", error="provider_not_enabled")
        return {"id": rec["id"], "state": "provider_paused"}

    if provider_fn is None and AIP.quota_wait_state("extract_bounce_replacement_contacts_v1"):
        return {"id":rec["id"],"state":"provider_quota_wait","attempt_consumed":False}

    # Claim attempt and persist BEFORE provider work; a crash must not allow
    # unbounded repeat API calls.
    attempt = int(rec["attempts"] or 0) + 1
    conn.execute(
        """UPDATE email_bounce_contact_recovery
           SET attempts=?,state='researching',last_attempt_at=?,updated_at=?
           WHERE id=? AND attempts=? AND state IN ('queued','retry_due')""",
        (attempt, now_str(), now_str(), rec["id"], rec["attempts"]),
    )
    conn.commit()
    blocked = _blocked_addresses(conn, rec["customer_id"], rec["old_email"])
    try:
        researched = CR.research_customer_contacts(
            conn, rec["customer_id"], research_fn=research_fn, allow_official_referral=True
        )
        conn.commit()
        evidence = list(researched.get("official_evidence") or [])[:8]
        candidates = []
        if evidence:
            output = (provider_fn or AIP.extract_bounce_contacts)({
                "company": customer["name"], "domain": customer["domain"],
                "bounced_email": rec["old_email"], "excluded_addresses": sorted(blocked),
                "official_evidence": evidence,
            })
            for raw in (output.get("candidates") or [])[:12]:
                if isinstance(raw, dict):
                    verified = _allowed_candidate(raw, evidence, blocked, customer["domain"])
                    if verified and verified["email"] not in {x["email"] for x in candidates}:
                        candidates.append(verified)
        # Research adapter already persisted deterministic official contacts.
        # Candidate extraction is useful when role/entity parsing missed one.
        for candidate in candidates:
            CR.persist_candidates(
                conn, customer, {"contacts": [candidate]},
                allowed_domains={CR._host(customer["domain"])}, allow_official_referral=True,
            )
        # Persist researched contact candidates before DNS MX lookups or AI drafting.
        conn.commit()
        for raw in conn.execute("SELECT * FROM contacts WHERE customer_id=? ORDER BY id",
                                (rec["customer_id"],)).fetchall():
            contact = dict(raw)
            addr = str(contact.get("email") or "").strip().lower()
            if addr in blocked or not addr:
                continue
            source = str(contact.get("source") or "")
            matched_cand = next((x for x in candidates if x["email"] == addr), None)
            if not matched_cand:
                continue
            if contact.get("is_do_not_send") and not BOUNCE.can_release_general_verification_dnd(contact):
                continue
            if not matched_cand.get("_mx_checked") and CHECK.check(addr, check_mx=True).get("result") != "通过":
                continue
            # A reply or separate outreach may have arrived while the AI ran.
            # Recheck after provider work before preparing a replacement.
            _, stale_reason = _eligible_customer(conn, rec)
            if stale_reason:
                _finish(conn, rec["id"], "blocked", error=stale_reason)
                return {"id": rec["id"], "state": "blocked",
                        "reason": stale_reason}
            if kind == "routing_issue":
                # An alternate local-part on the SAME domain cannot establish
                # that a 5.4.14 routing loop is solved. Keep all outbound gated.
                _finish(
                    conn, rec["id"], "routing_review",
                    evidence={"official_evidence": evidence, "candidate": addr,
                              "source": source, "attempt": attempt,
                              "bounce_type": kind},
                    contact_id=contact["id"],
                    error="5.4.x 路由循环；先核查域名邮件路由，不自动创建重发邮件",
                )
                NS.upsert_notification(
                    conn, dedupe_key=f"bounce-routing-review:{rec['id']}",
                    kind="email_bounce", severity="warning",
                    title=f"退信补救：已找到备用邮箱，需排查邮件路由 {addr}",
                    body="原退信属于邮件路由错误而非邮箱不存在的充分证据；已保存候选，待核查后再决定是否开发。",
                    customer_id=rec["customer_id"], bounce_id=rec["bounce_id"],
                )
                return {"id": rec["id"], "state": "routing_review",
                        "contact_id": contact["id"]}
            conn.execute(
                """UPDATE contacts SET is_do_not_send=0,verify_result='通过',
                   email_mx=1,verified_at=?,verify_note=? WHERE id=?""",
                (now_str(), "官网公开邮箱原文 + AI 摘录 + MX 核验；退信补救候选", contact["id"]),
            )
            contact["is_do_not_send"] = 0
            # Persist independent MX verification before invoking AI replacement drafting.
            conn.commit()
            draft = _create_replacement_draft(conn, rec, contact, kind)
            result_evidence = {
                "official_evidence": evidence, "candidate": addr,
                "source": source, "attempt": attempt, "bounce_type": kind,
            }
            _finish(conn, rec["id"], "awaiting_approval", evidence=result_evidence,
                    contact_id=contact["id"], draft_id=draft)
            NS.upsert_notification(
                conn, dedupe_key=f"bounce-contact-recovered:{rec['id']}",
                kind="email_bounce", severity="info",
                title=f"退信补救：找到替代邮箱，待审批 {addr}",
                body=f"AI 基于官网证据找到新联系人，已核验 MX，邮件 {draft} 需重新人工批准后发送。",
                customer_id=rec["customer_id"], outbox_id=draft, bounce_id=rec["bounce_id"],
            )
            return {"id": rec["id"], "state": "awaiting_approval", "draft_id": draft}
        if attempt >= MAX_ATTEMPTS:
            state, next_at = "exhausted", None
        else:
            state = "retry_due"
            next_at = (datetime.datetime.now() + datetime.timedelta(hours=COOLDOWN_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
        _finish(conn, rec["id"], state,
                evidence={"official_evidence": evidence, "found_count": len(candidates),
                          "attempt": attempt, "bounce_type": kind},
                error="no_approved_evidenced_alternative", next_at=next_at)
        return {"id": rec["id"], "state": state, "attempt": attempt}
    except AIP.ProviderQuotaError:
        conn.execute(
            """UPDATE email_bounce_contact_recovery SET attempts=?,state=?,last_attempt_at=?,
               next_attempt_at=?,updated_at=?
               WHERE id=? AND state='researching' AND attempts=?""",
            (rec["attempts"],rec["state"],rec.get("last_attempt_at"),
             rec.get("next_attempt_at"),now_str(),rec["id"],attempt),
        )
        return {"id":rec["id"],"state":"provider_quota_wait","attempt_consumed":False}
    except Exception as exc:
        is_quota = provider_quota_error(str(exc))
        state = "provider_paused" if is_quota else (
            "exhausted" if attempt >= MAX_ATTEMPTS else "retry_due"
        )
        next_at = None if state == "exhausted" else (
            datetime.datetime.now() + datetime.timedelta(hours=COOLDOWN_HOURS)
        ).strftime("%Y-%m-%d %H:%M:%S")
        if is_quota:
            next_at = None
            conn.execute(
                """UPDATE email_bounce_contact_recovery
                   SET state='provider_paused',next_attempt_at=NULL,
                       last_error='provider_quota: AI Provider 额度不足，全局暂停',
                       updated_at=?
                   WHERE state IN ('queued','retry_due')""",
                (now_str(),),
            )
            NS.upsert_notification(
                conn, dedupe_key="bounce-contact-provider-quota",
                kind="email_bounce", severity="warning",
                title="退信联系人搜索已暂停：AI Provider 额度用尽",
                body="所有待研究任务保持原次数。请恢复 AI Provider 额度后，在待审批页点击恢复研究；不会自动发信。",
            )
        _finish(conn, rec["id"], state, error=str(exc), next_at=next_at,
                evidence={"attempt": attempt, "provider_error": True})
        return {"id": rec["id"], "state": state, "error": str(exc)[:300]}


def resume_after_provider_recovery(conn) -> dict:
    """Explicit operator action; never resets consumed attempts."""
    changed = conn.execute(
        """UPDATE email_bounce_contact_recovery
           SET state=CASE WHEN attempts>=max_attempts THEN 'exhausted' ELSE 'retry_due' END,
               next_attempt_at=CASE WHEN attempts>=max_attempts THEN NULL ELSE ? END,
               last_error=NULL,updated_at=?
           WHERE state='provider_paused'""",
        (now_str(), now_str()),
    ).rowcount
    NS.resolve_notification(conn, "bounce-contact-provider-quota")
    return {"ok": True, "resumed": changed, "sent": False,
            "attempts_reset": False}


def summary(conn, limit: int = 30) -> dict:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT r.*,c.name customer_name,
                      b.status_code bounce_status_code,b.diagnostic bounce_diagnostic
               FROM email_bounce_contact_recovery r
               JOIN customers c ON c.id=r.customer_id
               LEFT JOIN email_bounces b ON b.id=r.bounce_id
               ORDER BY r.updated_at DESC,r.id DESC LIMIT ?""",
            (max(1, min(limit, 100)),),
        )
    ]
    counts = {
        str(r["state"]): r["n"]
        for r in conn.execute(
            "SELECT state,COUNT(*) n FROM email_bounce_contact_recovery GROUP BY state"
        )
    }
    for row in rows:
        bounce_meta = {
            "status_code":row.pop("bounce_status_code"),
            "diagnostic":row.pop("bounce_diagnostic"),
        }
        reason=bounce_type(bounce_meta)
        row["bounce_cause"]=reason
        row["search_not_solution"]=reason in NON_ADDRESS_FAILURES
        row["recovery_plan"] = evidence_recovery_plan(conn, row, bounce=bounce_meta)
        if row.get("replacement_draft_id"):
            row["stored_state"] = row["state"]
            row["state"] = row["recovery_plan"]["state"]
        # Make historical evidence visible without resetting a 2/2 research
        # budget or misrepresenting an existing contact as a verified buyer.
        # A valid old contact is NOT automatically a safe replacement.
        row["other_verified_contact_count"]=conn.execute(
            """SELECT COUNT(*) FROM contacts k
               WHERE k.customer_id=? AND k.verify_result='通过'
                 AND k.is_do_not_send=0 AND k.email IS NOT NULL
                 AND lower(k.email)<>lower(?)
                 AND COALESCE(k.email_status,'')<>'bounce'
                 AND NOT EXISTS(SELECT 1 FROM email_bounces b
                   WHERE b.customer_id=k.customer_id
                     AND lower(b.recipient)=lower(k.email))""",
            (row["customer_id"],row["old_email"]),
        ).fetchone()[0]
        row["other_unverified_official_contact_count"]=conn.execute(
            """SELECT COUNT(*) FROM contacts k
               WHERE k.customer_id=? AND k.verify_result='待核验'
                 AND k.email IS NOT NULL AND lower(k.email)<>lower(?)
                 AND k.source LIKE 'Agent官网研究:%'
                 AND NOT EXISTS(SELECT 1 FROM email_bounces b
                   WHERE b.customer_id=k.customer_id
                     AND lower(b.recipient)=lower(k.email))""",
            (row["customer_id"],row["old_email"]),
        ).fetchone()[0]
        try:
            row["evidence"] = json.loads(row.pop("evidence_json"))
        except Exception:
            row["evidence"] = {}
    active=[r for r in rows if r["state"] in ACTIVE_RECOVERY_STATES
            or r["state"] in POST_EXHAUSTION_STATES]
    closed=[r for r in rows if r not in active]
    return {"ok": True, "policy": RULE_VERSION, "max_attempts": MAX_ATTEMPTS,
            "counts": counts, "items": rows,
            "active_items": active, "history_items": closed,
            "active_count": len(active), "closed_count": len(closed)}
