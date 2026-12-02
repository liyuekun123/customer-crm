"""Lanjing retained accounts: import only customer-provided Luoke reply contact evidence.

Original Luoke history is immutable and READ ONLY. This *does not* import
Luoke business stages, permissions, tasks or messages. No outbound actions.
"""
from __future__ import annotations
from contact_identity_policy import mailbox_kind
import re
import sqlite3
from collections import Counter
from urllib.parse import urlparse

import legacy_customer_knowledge as LEGACY
import customer_knowledge_service as KNOWLEDGE
from db import IdGen, now_str
import services as SV

VERSION = "lanjing-historical-referral-contact-sync-v1"
SOURCE_PREFIX = "LUOKE_REPLIED_CONTACT:"
TEMP_HOLD = "Luoke真实回复联系人已引用；澜晶邮箱MX验证前保持禁发"
EARLY_REPLY_HOLD = (
    "历史真实回复联系人；澜晶现任身份、域名MX及旧合并记录限制仍需核验；禁止自动发送"
)
_EMAIL = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)
_AUTO_REPLY = re.compile(r"automatic reply|auto.?reply|out of office|autoreply|vacation response|自动回复|absence", re.I)
_PURCHASE = re.compile(r"purchas|procure|sourcing|buyer|采购|approvvigion|acquist",re.I)
_TECH = re.compile(r"research|r.?&.?d|technical|lab|研发|技术", re.I)
_MANAGEMENT = re.compile(r"coordinator|manager|director|ceo|general manage|owner|总监|经理", re.I)
_GENERIC = re.compile(r"^(?:info|sales|export|office|team|purchase|purchasing|marketing|support|hello|laboratorio|laboratory|test|admin)$",re.I)
_NO_FIT = re.compile(r"do not see an opportunity|not interested|do not contact|don.t contact|stop contacting|unsubscribe|不再联系|不需要|不考虑合作", re.I)
_QUOTED = re.compile(r"(?im)^\s*(?:From:|Da:|Von:|Sent:|De:|----+\s*original|on .{5,110} wrote:|\d{1,2}[./]\d{1,2}[./]\d{2,4}.{1,45}(?:alex|wrote:))")
_NAME = re.compile(r"^[\wÀ-ÿ'’.-]+(?:[ \t]+[\wÀ-ÿ'’.-]+){1,3}$")
_PHONE = re.compile(r"\+\s?\d[\d\s()\-]{8,18}\d")
BLOCKED_COUNTRIES = {"俄罗斯","伊朗","russia","iran","russian federation"}

def _domain(value):
    value=str(value or "").strip().lower()
    if not value:return ""
    u=urlparse(value if "://" in value else "https://"+value)
    return (u.hostname or "").removeprefix("www.")

def _company_match(address,customer):
    return bool(_domain(address.split("@")[-1]) and
                _domain(address.split("@")[-1])==_domain(customer.get("domain")))

def _signature(body,from_name):
    """Extract author-side signature, not names/emails from quoted prior threads."""
    body=_QUOTED.split(str(body or "")[:14000],maxsplit=1)[0]
    lines=[" ".join(x.strip().strip("*_").split()) for x in body.splitlines()]
    lines=[x for x in lines if x]
    tail=lines[-28:]
    role=next((x[:150] for x in tail if (_PURCHASE.search(x) or _TECH.search(x) or
               _MANAGEMENT.search(x)) and len(x)<85 and
               not x.startswith((">","<")) and not re.search(
                   r"[?]|^dear |^hello |^please |^your |^we |^thank |^re:|^subject:",
                   x,re.I)), "")
    name=""
    # Prefer an actual signature line immediately before the role.
    for index,x in enumerate(tail):
        if x==role and index>0:
            for prev in reversed(tail[max(0,index-3):index]):
                prev=re.sub(r"^(?:Mr\.?|Mrs\.?|Ms\.?|Dr\.?)\s+","",prev,flags=re.I).strip()
                if _NAME.fullmatch(prev) and not re.search(r"dear |regards|thank|email|company",prev,re.I):
                    name=prev[:120]
                    break
            if name:break
    if not name:
        raw=re.sub(r"^(?:Mr\.?|Mrs\.?|Ms\.?|Dr\.?)\s+","",str(from_name or "").strip(),flags=re.I).strip()
        if (_NAME.fullmatch(raw) and not _GENERIC.fullmatch(raw)
                and not re.search(r"message|automatic|email|customer|service|support|info",raw,re.I)
                and len(set(raw.casefold().split()))>1):
            name=raw[:120]
    phones=[]
    for line in tail:
        if len(line)<85:
            for m in _PHONE.findall(line):
                if m not in phones:phones.append(m.strip())
    return name,role,(phones[-1] if phones else "")

def _score(item):
    role=item["role"]
    score=35 if item["sender_matches_company"] else 0
    score+=85 if _PURCHASE.search(role) else 40 if _TECH.search(role) else 25 if _MANAGEMENT.search(role) else 0
    score+=35 if item["name"] else 0
    score+=10 if not _GENERIC.fullmatch(item["email"].split("@")[0]) else 0
    score+=int(item["date"][:4] or 0)-2025 if item["date"] else 0
    return score

def _candidates(conn,*,archive=None):
    archive=archive or LEGACY._connect_archive(LEGACY.archive_path()[0])
    customers={r["legacy_customer_id"]:dict(r) for r in conn.execute(
        """SELECT c.*,l.legacy_customer_id FROM customers c
           JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
           WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''""")}
    seen={}
    for row in archive.execute(
        """SELECT id,customer_id,from_addr,from_name,body_text,subject,
                  kind,match_status,received_at_bj
           FROM email_inbound
           WHERE kind='reply' AND match_status='applied'
           ORDER BY received_at_bj DESC,id DESC"""
    ):
        msg=dict(row)
        customer=customers.get(msg["customer_id"])
        if not customer or str(customer.get("country") or "").casefold() in BLOCKED_COUNTRIES:continue
        email=str(msg["from_addr"] or "").strip().lower()
        if not _EMAIL.fullmatch(email) or email.split("@")[-1] in {"luokechem.com","lanjingchemical.com"}:continue
        if _AUTO_REPLY.search(str(msg["subject"] or "")[:220]) or _AUTO_REPLY.search(str(msg["body_text"] or "")[:120]):continue
        name,role,phone=_signature(msg["body_text"],msg["from_name"])
        item={"customer_id":customer["id"],"legacy_customer_id":msg["customer_id"],
              "customer_name":customer["name"],"email":email,"name":name,
              "role":role,"phone":phone,"date":str(msg["received_at_bj"] or ""),
              "source_ref":"LUOKE:inbound_email:"+msg["id"],
              "sender_matches_company":_company_match(email,customer),
              "customer_domain":customer.get("domain")}
        item["negative_reply"]=bool(_NO_FIT.search(_QUOTED.split(str(msg["body_text"] or ""),maxsplit=1)[0][:1600]))
        item["score"]=_score(item)
        key=(item["customer_id"],email)
        # Newest source identity is authoritative for a repeated sender.
        if key not in seen:seen[key]=item
    return sorted(seen.values(),key=lambda x:(not x["sender_matches_company"],-x["score"],-int(x["date"][:4] or 0),x["customer_id"],x["email"]))

def _blocked(conn,identity,email,knowledge):
    restrictions=knowledge.execute(
       """SELECT * FROM contact_restrictions
          WHERE customer_identity_id=? AND severity='hard_block'
            AND (channel='all' OR
                 (channel='email' AND lower(trim(address))=?))
          """,("KID:"+identity,email)).fetchall()
    if restrictions:
        # A retired *combined contact row* can have hard flags solely to
        # prohibit using that obsolete merged card. This is not a customer
        # unsubscribe when two individual, non-blocked cards and their real
        # inbound replies prove the separate contact identities.
        import lanjing_historical_referral_intelligence as REFERRAL
        history=None
        for restriction in restrictions:
            r=dict(restriction)
            if (r.get("category")=="legacy_do_not_send" and
                    str(r.get("reason") or "").lower().startswith(
                        "legacy combined contact; use ")):
                if history is None:
                    try:
                        history=KNOWLEDGE.history(identity,max_evidence=120)
                    except Exception:
                        return "shared_hard_block"
                if REFERRAL.superseded_combined_card_restriction(
                        history,r,email):
                    continue
            return "shared_hard_block"
    if conn.execute(
       """SELECT 1 FROM email_bounces WHERE customer_id IN
           (SELECT lanjing_customer_id FROM lanjing_history_links WHERE legacy_customer_id=?)
          AND lower(trim(recipient))=? LIMIT 1""",(identity,email)).fetchone():
        return "current_bounce"
    if conn.execute(
       """SELECT 1 FROM contacts WHERE lower(trim(email))=?
          AND (is_do_not_send=1 AND
               (source NOT LIKE ? OR verify_note<>?))
          LIMIT 1""",(email,SOURCE_PREFIX+"%",TEMP_HOLD)).fetchone():
        return "explicit_contact_suppression"
    return None

def _schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_legacy_contact_sync_audit(
      source_ref TEXT NOT NULL,customer_id TEXT NOT NULL,email TEXT NOT NULL,
      outcome TEXT NOT NULL,contact_id TEXT,confidence TEXT NOT NULL,
      details TEXT NOT NULL,processed_at TEXT NOT NULL,
      PRIMARY KEY(source_ref,customer_id,email)
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_legacy_contact_sync_customer ON lanjing_legacy_contact_sync_audit(customer_id)")


def _reconcile_early_reply_holds(conn, *, limit=12) -> int:
    """Upgrade only our prior unverified evidence-only staging hold.

    Require exact immutable inbound proof and same verified company linkage.
    This is a *pending verification* transition, not an unsuppress/send action.
    """
    import lanjing_historical_referral_intelligence as REFERRAL
    changed=0
    rows=conn.execute(
        """SELECT c.id,c.customer_id,c.email,c.source,l.legacy_customer_id,
                  a.domain FROM contacts c
           JOIN lanjing_history_links l ON l.lanjing_customer_id=c.customer_id
           JOIN customers a ON a.id=c.customer_id
           WHERE c.verify_result='待核验' AND c.is_do_not_send=1
             AND c.verify_note=?
             AND c.source LIKE 'LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:%'
           ORDER BY c.id LIMIT ?""",
        (EARLY_REPLY_HOLD,max(1,min(int(limit),30))),
    ).fetchall()
    for raw in rows:
        c=dict(raw)
        try:
            history=KNOWLEDGE.history(c["legacy_customer_id"],max_evidence=120)
            matches=REFERRAL.prior_reply_correspondents(
                history,company_domain=c["domain"] or "")
        except Exception:
            continue
        if not any(
            x["email"]==str(c["email"]).lower()
            and c["source"]=="LUOKE_REPLIED_CONTACT:"+x["evidence_ref"]
            for x in matches
        ):
            continue
        done=conn.execute(
            """UPDATE contacts SET verify_note=?
               WHERE id=? AND verify_note=? AND verify_result='待核验'
                 AND is_do_not_send=1""",
            (TEMP_HOLD,c["id"],EARLY_REPLY_HOLD),
        ).rowcount
        if done:
            SV.log_change(
                conn,"contacts",c["id"],"verify_note",EARLY_REPLY_HOLD,
                TEMP_HOLD,
                reason="两者均为禁发临时验证状态；已证实独立历史真实回复来源，继续按原MX及限制门禁核验",
                actor="lanjing_legacy_referral_worker",
            )
            changed+=1
    return changed

def preview(conn,*,archive=None,knowledge=None):
    own_a=archive is None;own_k=knowledge is None
    a=archive or LEGACY._connect_archive(LEGACY.archive_path()[0])
    k=knowledge or KNOWLEDGE._connect()
    try:
        candidates=_candidates(conn,archive=a)
        rows=[]
        for it in candidates:
            same=conn.execute("SELECT id,verify_result,is_do_not_send,is_primary FROM contacts WHERE customer_id=? AND lower(trim(email))=?",(it["customer_id"],it["email"])).fetchone()
            blocked=_blocked(conn,it["legacy_customer_id"],it["email"],k)
            other=conn.execute("SELECT id FROM contacts WHERE customer_id<>? AND lower(trim(email))=? LIMIT 1",(it["customer_id"],it["email"])).fetchone()
            status=("blocked" if blocked else "existing" if same else
                    "review_customer_refusal" if it["negative_reply"] else
                    "review_cross_domain" if not it["sender_matches_company"] else
                    "review_duplicate" if other else "eligible")
            rows.append({**it,"decision":status,"reason":blocked,"existing_contact_id":same["id"] if same else None})
        from collections import Counter
        return {"total":len(rows),"decisions":dict(Counter(x["decision"] for x in rows)),"rows":rows}
    finally:
        if own_a:a.close()
        if own_k:k.close()

def synchronize(conn,*,limit=30,archive=None,knowledge=None,verify_fn=None):
    """Evidence-only upsert and bounded independent MX check, no email drafting."""
    import emailcheck as EC
    _schema(conn)
    _reconcile_early_reply_holds(conn)
    owned_k = knowledge is None
    current_knowledge = knowledge or KNOWLEDGE._connect()
    result=preview(conn,archive=archive,knowledge=current_knowledge)
    added=[];review=[];existed=[];promoted=[];blocked=[]
    for item in result["rows"]:
        if (len(added)+len(review)+len(existed)+len(blocked))>=max(1,min(int(limit),100)):break
        decision=item["decision"]
        if decision=="existing":existed.append(item["customer_id"]);continue
        if decision=="blocked":blocked.append(item["source_ref"]);continue
        if decision!="eligible":
            review.append({"customer_id":item["customer_id"],"email":item["email"],"reason":decision})
            conn.execute(
                """INSERT INTO lanjing_legacy_contact_sync_audit
                   (source_ref,customer_id,email,outcome,contact_id,confidence,details,processed_at)
                   VALUES(?,?,?,?,NULL,'needs_entity_or_permission_review',?,?)
                   ON CONFLICT DO NOTHING""",
                (item["source_ref"],item["customer_id"],item["email"],
                 decision,"No automatic contact creation or sending",now_str()))
            continue
        if conn.execute("SELECT 1 FROM lanjing_legacy_contact_sync_audit WHERE source_ref=? AND customer_id=? AND email=?",
                        (item["source_ref"],item["customer_id"],item["email"])).fetchone():continue
        cid=IdGen(conn,"contacts","CON").next()
        role_class="采购" if _PURCHASE.search(item["role"]) else ("R&D" if _TECH.search(item["role"]) else "管理" if _MANAGEMENT.search(item["role"]) else None)
        source=SOURCE_PREFIX+item["source_ref"]
        note=("客户历史真实回复的发件地址；并非澜晶已联系或联系人授权。"
              "首次发送仍需要独立人工审批。\n"
              "原始证据："+item["source_ref"]+"；时间："+item["date"]+
              "；已证实原发送域："+item["customer_domain"]+"；权重："+str(item["score"]))
        conn.execute(
          """INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,
             phone,source,verify_result,verify_note,is_do_not_send,is_primary,is_fallback,notes)
             VALUES(?,?,?,?,?,?,?,?,?,'待核验',?,1,0,0,?)""",
          (cid,item["customer_id"],item["name"] or None,item["role"] or None,role_class,item["email"],
           mailbox_kind(item["email"],item["name"]),item["phone"] or None,
           source,TEMP_HOLD,note))
        conn.execute(
          """INSERT INTO lanjing_legacy_contact_sync_audit
             (source_ref,customer_id,email,outcome,contact_id,confidence,details,processed_at)
             VALUES(?,?,?,?,?,?,?,?)""",
          (item["source_ref"],item["customer_id"],item["email"],"staged",cid,
           "authenticated_historical_reply_sender","awaiting_lanjing_mx_check",now_str()))
        SV.log_change(conn,"contacts",cid,"created",None,"待核验",
                      reason="历史客户回复来源的采购联系人同步；原邮件只读，发送仍经人工审核",
                      actor="lanjing_legacy_referral_worker")
        added.append({"contact_id":cid,"customer_id":item["customer_id"],
                      "email":item["email"],"score":item["score"]})
        # Only OUR newly staged temporary hold is machine-releasable.
        check=(verify_fn or EC.check)(item["email"],check_mx=True)
        if check.get("result")!="通过" or check.get("mx_status")!="ok":continue
        if _blocked(conn,item["legacy_customer_id"],item["email"],current_knowledge):
            continue
        conn.execute(
           """UPDATE contacts SET verify_result='通过',email_mx=1,verified_at=?,
              is_do_not_send=0,verify_note='洛可真实客户回复 + 澜晶独立MX通过；外发仍需人工审批'
              WHERE id=? AND verify_result='待核验' AND verify_note=?
                AND is_do_not_send=1""",(now_str(),cid,TEMP_HOLD))
        # Do not overwrite a human-chosen or established primary.
        human_primary=conn.execute("SELECT 1 FROM contacts WHERE customer_id=? AND id<>? AND is_primary=1 LIMIT 1",
                                    (item["customer_id"],cid)).fetchone()
        if not human_primary:
            conn.execute("UPDATE contacts SET is_primary=1 WHERE id=? AND is_do_not_send=0",(cid,))
        conn.execute("UPDATE lanjing_legacy_contact_sync_audit SET outcome='mx_verified',details='historical_replier_plus_current_MX' WHERE source_ref=? AND customer_id=? AND email=?",
                    (item["source_ref"],item["customer_id"],item["email"]))
        promoted.append(cid)
    # Existing pending candidates are retried without duplicating contact rows.
    for row in conn.execute(
        """SELECT c.* FROM contacts c JOIN lanjing_history_links l ON l.lanjing_customer_id=c.customer_id
           JOIN customers a ON a.id=c.customer_id
           WHERE c.source LIKE ? AND c.verify_result='待核验'
             AND c.is_do_not_send=1 AND c.verify_note=?
             AND a.excluded=0 AND COALESCE(a.merged_into,'')=''
           ORDER BY c.id LIMIT 8""",(SOURCE_PREFIX+"%",TEMP_HOLD)).fetchall():
        contact=dict(row)
        if contact["id"] in promoted:continue
        identity=conn.execute("SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
                              (contact["customer_id"],)).fetchone()
        if not identity or _blocked(conn,identity[0],contact["email"],current_knowledge):continue
        test=(verify_fn or EC.check)(contact["email"],check_mx=True)
        if test.get("result")!="通过" or test.get("mx_status")!="ok":continue
        if conn.execute("UPDATE contacts SET verify_result='通过',email_mx=1,verified_at=?,"
                        "is_do_not_send=0,verify_note='真实回复邮箱经澜晶MX核验；仍需人工审批发送' "
                        "WHERE id=? AND verify_note=? AND is_do_not_send=1",
                        (now_str(),contact["id"],TEMP_HOLD)).rowcount:
            promoted.append(contact["id"])
            if not conn.execute("SELECT 1 FROM contacts WHERE customer_id=? AND is_primary=1 LIMIT 1",
                                (contact["customer_id"],)).fetchone():
                conn.execute("UPDATE contacts SET is_primary=1 WHERE id=?",(contact["id"],))
    conn.commit()
    if owned_k:current_knowledge.close()
    return {"version":VERSION,"reviewed":result["total"],"added":added,"verified_ids":promoted,
            "existing_count":len(existed),"blocked_count":len(blocked),
            "needs_review":review,"sent":False,"drafted":False}
