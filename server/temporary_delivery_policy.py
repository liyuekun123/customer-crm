"""Temporary transport failure and bounded alternative contact recovery."""
import datetime as dt
import re
from db import now_str

PAUSE_MARKER="【连续邮箱满：暂停自动联系人背调】"
RECOVERY_REASON="temporary_mailbox_full"
MAX_FULL_CONTACTS=3

def category(status,diagnostic=""):
    s=str(status or "");d=str(diagnostic or "")
    if s in ("4.2.2","5.2.2") or re.search(r"mailbox (?:is )?full|out of storage space|over.?quota|quota exceeded",d,re.I):return "mailbox_full"
    if s.startswith("4.") or re.search(r"\b4[0-9]{2}\b",d):return "temporary_server_failure"
    if s=="5.1.1":return "recipient_not_found"
    return "server_rejection"

def available(conn):
    import database_access as DB_ACCESS
    return DB_ACCESS.table_exists(conn, "email_temporary_delivery_failures")

def cooldown(conn,address,now=None,*,repository=None):
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("email_temporary_delivery_failures"):return None
    row=store.temporary(str(address or "").strip().lower())
    if not row:return None
    try:
        at=dt.datetime.fromisoformat(row[1]); current=dt.datetime.fromisoformat(now or now_str())
        due=at+dt.timedelta(days=7 if category(row[0])=="mailbox_full" else 2)
        if current>=due:return None
    except (TypeError,ValueError):return None
    if store.reply_after(str(address).strip().lower(),row[1]):return None
    return {"reason":"temporary_delivery_cooldown","category":category(row[0]),"until":due.strftime("%Y-%m-%d %H:%M:%S"),"outbox_id":row[2]}

def research_paused(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return bool(repo.row("schedule_paused",cid,PAUSE_MARKER+"%"))

def full_sequence(conn,cid):
    # Most recent consecutive confirmed DSN outcomes since a real reply.
    # No inference from silence or merely SMTP accepted. Dedup addresses.
    latest=conn.execute("SELECT max(received_at_bj) FROM email_inbound WHERE customer_id=? AND kind='reply' AND match_status='applied'",(cid,)).fetchone()[0] or ""
    rows=conn.execute("""SELECT recipient,status_code,occurred_at FROM email_temporary_delivery_failures t JOIN email_outbox e ON e.id=t.outbox_id WHERE e.customer_id=? AND occurred_at>?
      UNION ALL SELECT recipient,status_code,bounced_at FROM email_bounces WHERE customer_id=? AND match_status='applied' AND bounced_at>? ORDER BY 3 DESC""",(cid,latest,cid,latest)).fetchall()
    addresses=set()
    for r in rows:
        if category(r[1])!="mailbox_full":break
        addresses.add(r[0].lower())
    return addresses

def _review(conn,cid,eid,recipient,when,paused,owner,country,tz):
    from db import IdGen
    from zoneinfo import ZoneInfo
    import services as S
    marker=PAUSE_MARKER if paused else "【邮箱满复核】"+recipient
    if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ?",(cid,marker+"%")).fetchone():return
    try:zone=ZoneInfo(tz or "Asia/Shanghai")
    except Exception:zone=ZoneInfo("Asia/Shanghai")
    earliest=dt.datetime.fromisoformat(when).replace(tzinfo=ZoneInfo("Asia/Shanghai"))+dt.timedelta(days=7)
    local=earliest.astimezone(zone)
    day=S.next_workday(local.date(),country)
    due=dt.datetime.combine(day,dt.time(10),zone)
    if due<local:due=dt.datetime.combine(S.next_workday(day+dt.timedelta(days=1),country),dt.time(10),zone)
    at=now_str();tid=IdGen(conn,"tasks","TSK").next()
    conn.execute("""INSERT INTO tasks(id,customer_id,event_id,action,due_date,kind,priority,note,status,is_send,worker_state,assigned_user_id,created_by_user_id,created_at,updated_at)
      VALUES(?,?,?,?,?,'action','A',?,'open',0,'manual_only',?,?,?,?)""",
      (tid,cid,eid,"人工复核企业及联系人活跃度" if paused else "复核邮箱容量及备用采购联系人",due.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),marker+"\n"+("连续3个不同邮箱满，暂停自动联系人背调；人工复核后才恢复。" if paused else "已启动备用联系人恢复；不重复QEV，不自动重发。"),owner,owner,at,at))
    S.log_change(conn,"tasks",tid,"status",None,"open",actor="temporary_delivery_dsn",reason=marker)

def record_effects(conn,outbox,item,recipient,when,*,bid):
    import services as S
    from db import IdGen
    import notification_service as N
    from email.utils import getaddresses
    from email_bounce_service import C
    status=str(item.get("status_code") or "")
    diag=str(item.get("diagnostic") or "")[:1800]
    cat=category(status,diag)
    label="邮箱空间不足" if cat=="mailbox_full" else "临时服务器投递失败"
    reason=f"{label} · {status} · {diag}"
    affected={r[0] for r in conn.execute("SELECT recipient FROM email_temporary_delivery_failures WHERE outbox_id=?",(outbox["id"],))}
    envelope={a.lower() for _,a in getaddresses([outbox.get("to_addr") or "",outbox.get("cc") or ""]) if a}
    new="temporary_delivery_failure" if envelope and envelope<=affected else "partial_temporary_delivery_failure"
    if str(item.get("action") or "").lower()=="delayed":new="temporary_delivery_pending"
    old=outbox.get("delivery_status")
    if old not in ("bounced","partial_bounce","partial_smtp_refusal","sender_domain_blocklisted") and (not outbox.get("last_bounce_at") or when>=outbox["last_bounce_at"]):
        conn.execute("UPDATE email_outbox SET delivery_status=?,last_bounce_at=?,last_bounce_reason=?,updated_at=? WHERE id=?",(new,when,reason,now_str(),outbox["id"]))
        S.log_change(conn,"email_outbox",outbox["id"],"delivery_status",old,new,reason=reason,actor="temporary_delivery_dsn")
    cid=outbox["customer_id"]
    eid=C.add_event(conn,IdGen(conn,"events","EVT"),cid,contact_id=outbox.get("contact_id"),channel="email",direction="in",
        event_type="投递异常",occurred_at_bj=when,subject="临时投递失败："+str(outbox.get("subject") or recipient),
        body=reason+"\n原邮件："+outbox["id"]+"；保留发送历史，不自动重发，不禁联。",summary=label,
        outcome="等待复核；不永久禁联",source="temporary_delivery_dsn",message_id=item.get("dsn_message_id"))
    N.upsert_notification(conn,dedupe_key="temporary-delivery:"+bid,kind="email_delivery_issue",severity="warning",
        title=f"{label}：{recipient}",body=f"{outbox['id']}；{reason}。不自动重发、不禁联。",customer_id=cid,outbox_id=outbox["id"])
    if cat=="mailbox_full":
        c=conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
        if c and c["owner_user_id"] and not c["excluded"] and not c["merged_into"] and c["status"] not in ("暂停","不再开发","无效联系人"):
            paused=len(full_sequence(conn,cid))>=MAX_FULL_CONTACTS or research_paused(conn,cid)
            if not cooldown(conn,recipient):return eid
            _review(conn,cid,eid,recipient,when,paused,c["owner_user_id"],c["country"],c["tz"])
            import lanjing_qev_contact_recovery as R
            R.ensure_schema(conn)
            if paused:
                for job in conn.execute("SELECT * FROM crm_contact_recovery_jobs WHERE customer_id=? AND state NOT IN ('completed','needs_human','closed','awaiting_approval')",(cid,)).fetchall():
                    R._transition(conn,dict(job),"needs_human","consecutive_mailbox_full_research_paused")
            else:
                contact=conn.execute("SELECT id FROM contacts WHERE customer_id=? AND lower(trim(email))=? ORDER BY id LIMIT 1",(cid,recipient)).fetchone()
                if contact:
                    stamp=now_str()
                    import database_access as DB_ACCESS
                    if DB_ACCESS.db_dialect(conn)=="postgresql":
                        row=conn.execute("""INSERT INTO crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,next_worker_at,last_reason,created_at,updated_at)
                          VALUES(?,?,?,?,?,?,'pending',?,'mailbox_full_alternative_contact',?,?) ON CONFLICT DO NOTHING RETURNING id""",(cid,c["owner_user_id"],contact[0],recipient,when,RECOVERY_REASON,stamp,stamp,stamp)).fetchone()
                        if row:R._event(conn,int(row[0]),None,"pending","mailbox_full_alternative_contact")
                    else:
                        cur=conn.execute("""INSERT OR IGNORE INTO crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,next_worker_at,last_reason,created_at,updated_at)
                          VALUES(?,?,?,?,?,?,'pending',?,'mailbox_full_alternative_contact',?,?)""",(cid,c["owner_user_id"],contact[0],recipient,when,RECOVERY_REASON,stamp,stamp,stamp))
                        if cur.rowcount:R._event(conn,cur.lastrowid,None,"pending","mailbox_full_alternative_contact")
    return eid
