"""Import retained Luoke contact CARD facts as unverified Lanjing CRM candidates.

Only immutable shared knowledge; never auto-authorizes, ranks as primary,
creates outboxes, re-enables blocked addresses, or changes customer status.
"""
import re
import customer_knowledge_service as KNOWLEDGE
from db import IdGen,now_str
import services as SV

VERSION="lanjing-legacy-card-contact-sync-v1"
PREFIX="LUOKE_SAVED_CONTACT:"
HOLD="洛可历史联系人档案；澜晶需重新核实目前任职、邮箱与联系资格"
EMAIL=re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}",re.I)
INVALID={"退信","无MX","封禁","语法非法"}
def sync(conn,*,limit=250,knowledge=None):
    own=knowledge is None
    k=knowledge or KNOWLEDGE._connect()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_saved_contact_sync_audit(
          legacy_contact_id TEXT NOT NULL, customer_id TEXT NOT NULL,
          email TEXT NOT NULL, outcome TEXT NOT NULL,
          contact_id TEXT,updated_at TEXT NOT NULL,
          PRIMARY KEY(legacy_contact_id,customer_id,email))""")
        created=[];existing=0;blocked=0;cross_domain=0
        ids={r["legacy_customer_id"]:dict(r) for r in conn.execute(
            """SELECT c.id,c.name,c.domain,c.country,l.legacy_customer_id
               FROM customers c JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
               WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''""")}
        prior={ (r["customer_id"],str(r["email"] or "").lower()) for r in
            conn.execute("SELECT customer_id,email FROM contacts") }
        queue=k.execute(
          """SELECT a.*,b.legacy_customer_id FROM contact_identity a
             JOIN customer_identity b ON b.identity_id=a.customer_identity_id
             ORDER BY a.legacy_contact_id""")
        for record in queue:
            r=dict(record);customer=ids.get(r["legacy_customer_id"])
            if not customer:continue
            if str(customer.get("country") or "").casefold() in {"伊朗","俄罗斯","iran","russia"}:continue
            for email in sorted(set(x.lower() for x in EMAIL.findall(str(r.get("business_email") or "")))):
                if len(created)>=max(1,int(limit)):break
                key=(customer["id"],email)
                if key in prior:existing+=1;continue
                if conn.execute("SELECT 1 FROM lanjing_saved_contact_sync_audit WHERE legacy_contact_id=? AND customer_id=? AND email=?",
                     (r["legacy_contact_id"],customer["id"],email)).fetchone():continue
                hard=k.execute(
                  """SELECT 1 FROM contact_restrictions WHERE customer_identity_id=?
                     AND severity='hard_block' AND (channel='all' OR
                        (channel='email' AND lower(trim(address))=?)) LIMIT 1""",
                  (r["customer_identity_id"],email)).fetchone()
                excluded=bool(hard or r["legacy_is_do_not_send"] or
                              str(r["legacy_verify_result"] or "") in INVALID or
                              str(r["legacy_email_status"] or "") in INVALID)
                if excluded:decision="historical_suppression"
                elif conn.execute("SELECT 1 FROM contacts WHERE lower(trim(email))=? LIMIT 1",(email,)).fetchone():
                    decision="other_account_identity_review"
                else:decision="staged_pending_reverification"
                cid=None
                if decision=="staged_pending_reverification":
                    # Pending verification is distinct from actual opt-out.
                    # Outreach still requires independent proof and approval.
                    cid=IdGen(conn,"contacts","CON").next()
                    conn.execute("""INSERT INTO contacts(
                         id,customer_id,name,role,role_class,email,phone,whatsapp,
                         source,verify_result,verify_note,is_do_not_send,
                         is_primary,is_fallback,notes)
                         VALUES(?,?,?,?,?,?,?,?,?,'待核验',?,0,0,0,?)""",
                         (cid,customer["id"],r["name"] or None,r["role"] or None,
                          r["role_class"] or None,email,r["phone"] or None,
                          r["whatsapp"] or None,PREFIX+r["legacy_contact_id"],HOLD,
                          "洛可历史名片原始资料（不是澜晶新验证或营销授权）；来源 "+
                          str(r.get("source_evidence") or "")[:180]))
                    prior.add(key)
                    created.append({"id":cid,"customer_id":customer["id"],"email":email})
                    SV.log_change(conn,"contacts",cid,"created",None,"待核验",
                        reason="只同步历史联系人原始资料，必须重新验证后才能外发",
                        actor="lanjing_legacy_card_sync")
                elif decision=="historical_suppression":blocked+=1
                else:cross_domain+=1
                conn.execute("""INSERT INTO lanjing_saved_contact_sync_audit
                 (legacy_contact_id,customer_id,email,outcome,contact_id,updated_at)
                  VALUES(?,?,?,?,?,?)""",
                  (r["legacy_contact_id"],customer["id"],email,decision,cid,now_str()))
        conn.commit()
        return {"version":VERSION,"added":created,"new":len(created),
                "existing":existing,"suppressed":blocked,
                "identity_review":cross_domain,"sent":False}
    finally:
        if own:k.close()
