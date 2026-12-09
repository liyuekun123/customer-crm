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
    from database_access import table_exists
    return table_exists(conn,"crm_qev_verifications")

def errors(conn,row,*,require_missing=False,repository=None):
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    row=dict(row)
    if not store.available("crm_qev_verifications"):
        return ["QEV 核验数据不可用"] if require_missing or Q.required() else []
    from sales_recipient_policy import actual_reply
    from lanjing_initial_outreach_service import _manual_recipient_addresses
    import lanjing_internal_delivery_selftest as SELFTEST
    owner_test=SELFTEST.is_selftest(row)
    manual_addrs=_manual_recipient_addresses(row)
    if owner_test:
        if store.dialect=="sqlite":return []
        evidence=SELFTEST.evidence_errors(row,store)
        if evidence:return evidence
    # Once QEV is commissioned (at least one paid audit), missing cached
    # proof is not an exception for the separate 4193 process, which does
    # not carry the QEV API key or CRM's AI-writing environment switch.
    require_missing=store.dialect=="postgresql" or require_missing or Q.required() or store.commissioned()
    issues=[]
    for addr in addresses(row):
        norm=Q.normalize(addr)
        raw=store.qev(norm)
        if raw and raw["verdict"]=="invalid":
            issues.append("QEV 已核实邮箱无效："+addr);continue
        from temporary_delivery_policy import cooldown
        wait=cooldown(conn,addr,repository=store)
        if wait:
            issues.append("临时投递失败，复核前暂停触达："+addr+"；最早 "+wait["until"]);continue
        if not raw and (not require_missing or owner_test):continue
        a=Q.assess_cached(
            conn,raw,addr,
            customer_id=row.get("customer_id"),
            contact_id=row.get("contact_id") if addr==Q.normalize(row.get("to_addr")) else None,
            repository=store,
            manual_authorized=bool(norm and norm in manual_addrs),
        )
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

def recovery_hold(conn,email_id,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Recovery hold connection mismatch")
    r=repository.hold_audit(email_id) if repository else conn.execute("SELECT actor,reason FROM change_log WHERE entity='email_outbox' AND entity_id=? AND field='review_held_at' ORDER BY id DESC LIMIT 1",(email_id,)).fetchone()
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

def outcome_stats(conn,*,repository=None):
    """Temporal proof only: unique legacy attempt or immutable per-call result.
    SMTP accepted without DSN is not proof of final delivery."""
    from collections import Counter
    from qev_repository import QEVRepository
    from temporary_delivery_policy import category
    from email_bounce_service import proven_missing_mailbox
    repo=repository or QEVRepository(conn)
    stats=Counter()
    if "crm_qev_verifications" not in {r[0] for r in repo.query("badge_tables")}:return {}
    rows=list(repo.query("delivery_outcomes",*()))
    if not rows:return {}
    has_temp="email_temporary_delivery_failures" in {r[0] for r in repo.query("tables")}
    temp_by_key=None
    perm_by_key=None
    if repository is None:
        outbox_ids=list({
            r["id"] for r in rows
            if r["verdict"] in ("valid","invalid","unknown") and r["id"]
        })
        temp_by_key={}
        perm_by_key={}
        for offset in range(0,len(outbox_ids),200):
            chunk=outbox_ids[offset:offset+200]
            marks=",".join("?" for _ in chunk)
            if has_temp:
                order="occurred_at DESC NULLS LAST, id DESC" if repo.index else "occurred_at DESC, id DESC"
                for tr in conn.execute(
                    f"SELECT outbox_id, lower(trim(recipient)) AS recip, status_code "
                    f"FROM email_temporary_delivery_failures "
                    f"WHERE outbox_id IN ({marks}) ORDER BY {order}",
                    chunk,
                ):
                    key=(tr["outbox_id"],tr["recip"])
                    if key not in temp_by_key:
                        temp_by_key[key]=(tr["status_code"],)
            b_order="bounced_at DESC NULLS LAST, id DESC" if repo.index else "bounced_at DESC, id DESC"
            for br in conn.execute(
                f"SELECT outbox_id, lower(trim(recipient)) AS recip, status_code, diagnostic, action "
                f"FROM email_bounces "
                f"WHERE outbox_id IN ({marks}) AND match_status='applied' ORDER BY {b_order}",
                chunk,
            ):
                key=(br["outbox_id"],br["recip"])
                if key not in perm_by_key:
                    perm_by_key[key]={
                        "status_code":br["status_code"],
                        "diagnostic":br["diagnostic"],
                        "action":br["action"],
                    }
    for r in rows:
        if r["verdict"] not in ("valid","invalid","unknown"):
            stats["unresolved_at_send"]+=1;continue
        prefix=r["verdict"]
        stats[prefix+"_sent"]+=1
        if temp_by_key is not None and perm_by_key is not None:
            key=(r["id"],str(r["to_addr"] or "").strip().lower())
            temp=temp_by_key.get(key) if has_temp else None
            permanent=perm_by_key.get(key)
        else:
            temp=repo.query("delivery_temporary",*(r["id"],r["to_addr"])).fetchone() if has_temp else None
            permanent=repo.query("delivery_permanent",*(r["id"],r["to_addr"])).fetchone()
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
