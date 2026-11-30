"""Cached QEV admission and invalid-address outbox protection; no paid calls."""
from email.utils import getaddresses
import sqlite3
import quickemailverification_service as Q

def addresses(row):
    """QEV is a customer To-recipient gate, not a CC permission gate.

    Manually supplied CC addresses do not require QEV evidence and cannot
    trigger QEV hold/cancel/recovery. An address also in To is still checked.
    SMTP MIME recipient validation, approval hash and real delivery evidence
    remain independently enforced for both To and CC.
    """
    return list(dict.fromkeys(a.lower() for _,a in getaddresses([str(row.get("to_addr") or "")]) if a))

def available(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='crm_qev_verifications'").fetchone())

def errors(conn,row,*,require_missing=False,repository=None):
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    row=dict(row)
    if not store.available("crm_qev_verifications"):
        return ["QEV 核验数据不可用"] if require_missing or Q.required() else []
    from sales_recipient_policy import actual_reply
    from lanjing_internal_delivery_selftest import is_selftest
    if is_selftest(row):
        if store.dialect=="postgresql":return ["PG owner-test evidence not ported"]
        return []
    # Once QEV is commissioned (at least one paid audit), missing cached
    # proof is not an exception for the separate 4193 process, which does
    # not carry the QEV API key or CRM's AI-writing environment switch.
    require_missing=store.dialect=="postgresql" or require_missing or Q.required() or store.commissioned()
    issues=[]
    for addr in addresses(row):
        raw=store.qev(Q.normalize(addr))
        if raw and raw["verdict"]=="invalid":
            issues.append("QEV 已核实邮箱无效："+addr);continue
        from temporary_delivery_policy import cooldown
        wait=cooldown(conn,addr,repository=store)
        if wait:
            issues.append("临时投递失败，复核前暂停触达："+addr+"；最早 "+wait["until"]);continue
        if not raw and not require_missing:continue
        a=Q.assess_cached(conn,raw,addr,customer_id=row.get("customer_id"),contact_id=row.get("contact_id") if addr==Q.normalize(row.get("to_addr")) else None,repository=store)
        if not a["allowed"]:issues.append("QEV 收件人待复核："+addr+" ("+str(a["reason"])+")")
    # A real temporary SMTP/DSN failure remains independent of QEV.
    # Never query QEV for CC-only addresses, even if a cached verdict exists.
    from temporary_delivery_policy import cooldown
    primary=set(addresses(row))
    for addr in dict.fromkeys(a.lower() for _,a in getaddresses([str(row.get("cc") or "")]) if a):
        if addr in primary:continue
        wait=cooldown(conn,addr,repository=store)
        if wait:
            issues.append("临时投递失败，复核前暂停触达："+addr+"；最早 "+wait["until"])
    return issues

def invalid_addresses(conn,row,*,repository=None):
    return [a for a in addresses(dict(row)) if Q.explicitly_invalid(conn,a,repository=repository)]

def hold_unapproved(conn,only_id=None):
    """Only unapproved, never handed off drafts; preserve content and thread."""
    import services as A
    from db import now_str
    from multi_sales_original_draft_m632 import _has_personal_handoff
    ids=[]
    for r in conn.execute("SELECT * FROM email_outbox WHERE status IN ('draft','awaiting_approval') AND review_held_at IS NULL"+(" AND id=?" if only_id else ""), (only_id,) if only_id else ()).fetchall():
        e=dict(r)
        if not invalid_addresses(conn,e) or e.get("approval_status")=="approved" or any(e.get(k) for k in ("approved_at","approved_content_hash","scheduled_at","sent_at","email_mcp_msgid","smtp_message_id")) or _has_personal_handoff(conn,e["id"]):continue
        stamp=now_str()
        n=conn.execute("UPDATE email_outbox SET review_held_at=?,updated_at=? WHERE id=? AND content_hash IS ? AND status IN ('draft','awaiting_approval') AND review_held_at IS NULL",(stamp,stamp,e["id"],e["content_hash"])).rowcount
        if n:
            A.log_change(conn,"email_outbox",e["id"],"review_held_at",None,stamp,actor="qev_delivery_policy",reason="QEV 确认无效邮箱，暂停开发；由既有替代联系人研究处理")
            ids.append(e["id"])
    return ids

def recovery_hold(conn,email_id):
    r=conn.execute("SELECT actor,reason FROM change_log WHERE entity='email_outbox' AND entity_id=? AND field='review_held_at' ORDER BY id DESC LIMIT 1",(email_id,)).fetchone()
    return bool(r and r[0]=="qev_delivery_policy" and str(r[1]).startswith("QEV 确认无效邮箱"))

def reconcile_pending(database):
    """Autonomous worker: durable signed cancellation only; uncertain receipt
    remains protected by physical admission, never re-post or requeue."""
    from db import get_conn
    from multi_sales_personal_delivery_writer_m653 import cancel_once
    c=get_conn()
    try:
        held=hold_unapproved(c)
        rows=[dict(r) for r in c.execute("SELECT e.* FROM email_outbox e JOIN personal_email_handoff_intents h ON h.email_id=e.id WHERE e.status='scheduled' AND h.state='accepted'").fetchall()]
        candidates=[(r["sales_owner_user_id"],r["id"]) for r in rows if invalid_addresses(c,r)]
        c.commit()
    finally:c.close()
    result={}
    for actor,id in candidates:
        try:
            r=cancel_once(database,actor,id)
            result[id]=r.get("state") or r.get("status")
        except Exception as exc:result[id]=type(exc).__name__
    return {"held":held,"cancel_results":result,"sent":False}

def outcome_stats(conn):
    """Temporal proof only: unique legacy attempt or immutable per-call result.
    SMTP accepted without DSN is not proof of final delivery."""
    from collections import Counter
    stats=Counter()
    if not available(conn):return {}
    for r in conn.execute("""SELECT e.id,e.to_addr,e.sent_at,e.delivery_status,e.last_bounce_at,
        CASE WHEN p.audit_id IS NOT NULL THEN p.provider_verdict
             WHEN (SELECT count(*) FROM crm_qev_api_audit a WHERE a.email=v.email)=1
                  AND v.checked_at<=e.sent_at AND a.result=v.status THEN v.verdict
             ELSE NULL END verdict
        FROM email_outbox e JOIN crm_qev_verifications v ON lower(trim(e.to_addr))=v.email
        JOIN crm_qev_api_audit a ON a.id=(SELECT b.id FROM crm_qev_api_audit b
            LEFT JOIN crm_qev_api_evidence p2 ON p2.audit_id=b.id
            WHERE b.email=v.email AND b.requested_at<=e.sent_at
              AND (p2.completed_at IS NULL OR p2.completed_at<=e.sent_at)
            ORDER BY b.requested_at DESC,b.id DESC LIMIT 1)
        LEFT JOIN crm_qev_api_evidence p ON p.audit_id=a.id
        WHERE e.sent_at IS NOT NULL"""):
        if r["verdict"] not in ("valid","invalid","unknown"):
            stats["unresolved_at_send"]+=1;continue
        prefix=r["verdict"]
        stats[prefix+"_sent"]+=1
        from temporary_delivery_policy import category,available as temp_available
        from email_bounce_service import proven_missing_mailbox
        temp=conn.execute("SELECT status_code FROM email_temporary_delivery_failures WHERE outbox_id=? AND recipient=lower(trim(?)) ORDER BY occurred_at DESC LIMIT 1",(r["id"],r["to_addr"])).fetchone() if temp_available(conn) else None
        permanent=conn.execute("SELECT status_code,diagnostic,action FROM email_bounces WHERE outbox_id=? AND lower(trim(recipient))=lower(trim(?)) AND match_status='applied' ORDER BY bounced_at DESC LIMIT 1",(r["id"],r["to_addr"])).fetchone()
        if permanent:
            b=dict(permanent)
            cat="recipient_not_found" if proven_missing_mailbox(b) else category(b["status_code"],b["diagnostic"])
            stats[prefix+"_bounced"]+=1;stats[prefix+"_"+cat]+=1
        elif temp:
            stats[prefix+"_temporary"]+=1;stats[prefix+"_"+category(temp[0])]+=1
        elif r["delivery_status"]=="bounced" or r["last_bounce_at"]:
            stats[prefix+"_bounced"]+=1;stats[prefix+"_unclassified_failure"]+=1
        else:stats[prefix+"_no_bounce_observed"]+=1
    return dict(stats)
