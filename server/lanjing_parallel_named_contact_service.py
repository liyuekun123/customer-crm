"""Worker-side personal email lane: parallel to corporate inbox, approval only."""
import json
import re
import time
import emailcheck as EC
import lanjing_initial_outreach_service as FIRST
import lanjing_legacy_card_contact_sync as CARDS
import lanjing_verified_research_outreach_service as OFFICIAL
import agent_work_service as AWS
import approval_budget_service as BUDGET
import customer_lifecycle_service as LIFE
import email_ai_provider as AIP
import lanjing_sequential_contact_policy as SEQUENTIAL
import email_outbox_service as EOS
import lanjing_contact_priority as CONTACT_PRIORITY
import services as SV
from db import get_conn, IdGen, now_str

VERSION="lanjing-sequential-contact-v3-named-first"
ACTION="审核客户收件人顺序轮换的待审批邮件"
PREFIX=("LUOKE_SAVED_CONTACT:","LUOKE_REPLIED_CONTACT:",
        "LUOKE readonly historical contact:","Agent官网研究:",
        "External Agent API:")
GENERAL={"info","contact","office","sales","support","admin","marketing","mktg",
         "poczta","product_request","inquiry","enquiry","service","help",
         "hello","mail","noreply","no-reply","purchase","purchasing",
         "procurement","sourcing","buyer","buying","supplychain","supply-chain",
         "supply_chain","technical","lab","rnd","r&d","research","development",
         "grievance","grievancecell","complaint","complaints","privacy","legal",
         "hr","recruitment","career","careers","jobs"}

_GENERIC_TITLE_SAFE_RE = re.compile(
    r"\b(?:deputy\s+general\s+manager|assistant\s+general\s+manager|"
    r"general\s+manager|director\s+general|general\s+director|general\s+counsel|"
    r"general\s+superintendent)\b",
    re.I,
)
_GENERIC_NAME_ROLE_RE = re.compile(
    r"\b(?:general\s+(?:inquiry|enquiry|mailbox|contact|info|desk|email)|"
    r"department|mailbox|not\s+proven\s+personal|not\s+personal)\b|"
    r"^(?:general|generic|info|contact|office|admin|sales|support)$|公共|部门|通用邮箱",
    re.I,
)
_NAMED_ROLE_CLASSES = frozenset({
    "采购", "R&D", "老板", "管理层", "管理", "技术研发", "技术",
    "procurement", "management", "technical", "Management",
})

def _named(c):
    email=str(c.get("email") or "").lower()
    local=email.partition("@")[0]
    role=str(c.get("role_class") or "").strip().lower()
    name=str(c.get("name") or "").strip().lower()
    name_scrubbed=_GENERIC_TITLE_SAFE_RE.sub(" ", name).strip()
    role_scrubbed=_GENERIC_TITLE_SAFE_RE.sub(" ", role).strip()
    departmental = bool(re.match(
        r"^(?:purchase|purchasing|procurement|sourcing|buyer|buying|"
        r"supply[._-]?chain|technical|formulation|lab|rnd|r[._-]?d|"
        r"grievance(?:cell)?|complaints?|privacy|legal|hr|recruitment)"
        r"(?:[._-].*)?$",local))
    return (local not in GENERAL and not departmental
            and not any(x in local for x in ("request", "inquiry", "enquiry"))
            and not _GENERIC_NAME_ROLE_RE.search(role_scrubbed)
            and not _GENERIC_NAME_ROLE_RE.search(name_scrubbed)
            and bool(name or c.get("role_class") in _NAMED_ROLE_CLASSES))

def _eligible(conn,a,c,*,pending=False,allow_general=False):
    addr=str(c.get("email") or "").strip().lower()
    domain=re.sub(r"^https?://","",str(a.get("domain") or "").lower()).split("/")[0].removeprefix("www.")
    is_named=_named(c)
    local=addr.partition("@")[0]
    if CONTACT_PRIORITY.priority(c)[0]>=90:
        return False  # e.g. recruitment/legal is not an additive buyer route
    if not CONTACT_PRIORITY.cold_referral_eligible(c):
        return False  # new recipient rotation may not target sales desks
    # Historical corporate mailboxes still need an independent MX check;
    # old records do not prove a buyer's identity or transfer permission.
    general_fallback=(
        allow_general and local in {"info","contact","inquiry","enquiry",
                                    "office","sales","hello"}
        and str(c.get("source") or "").startswith(
            ("Agent官网研究:",CARDS.PREFIX)))
    if (not FIRST._EMAIL.fullmatch(addr) or addr.rsplit("@",1)[-1]!=domain
        or not (is_named or general_fallback)
        or not str(c.get("source") or "").startswith(PREFIX)
        or a.get("excluded") or a.get("merged_into")):return False
    if not LIFE.automatic_outreach_guard(conn,a["id"])["allowed"]:return False
    if str(c.get("email_status") or "").lower() in {"bounce","退信","封禁"}:return False
    if conn.execute("SELECT 1 FROM events WHERE lower(trim(COALESCE(bounce_addr,'')))=? LIMIT 1",(addr,)).fetchone():return False
    if conn.execute("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=?
       AND field IN ('is_do_not_send','verify_result','email')
       AND actor NOT IN ('lanjing_legacy_card_sync','lanjing_parallel_person_verifier','lanjing_research_verifier','lanjing_legacy_referral_worker','lanjing_contact_dnd_reclass_v1','system','agent') LIMIT 1""",(c["id"],)).fetchone():return False
    if pending:
        historical=(str(c["source"]).startswith(CARDS.PREFIX)
                    and c.get("verify_note")==CARDS.HOLD)
        imported=(str(c["source"]).startswith("External Agent API:")
                  and c.get("verify_note")=="external_agent_unverified_needs_research")
        if not ((historical or imported)
                and c.get("verify_result")=="待核验"
                and c.get("is_do_not_send") in (0,1)):return False
    elif FIRST._contact_errors(c):return False
    try:
        # The legacy card lane needs its historical link, but a newly added
        # customer and its imported business card do NOT have such a link.
        # Still run full independent history/DNC lookup without requiring a
        # Luoke relationship that never existed.
        requires_legacy_link=str(c.get("source") or "").startswith(
            ("LUOKE_SAVED_CONTACT:","LUOKE readonly historical contact:",
             "LUOKE_REPLIED_CONTACT:"))
        checked,history=FIRST._facts(
            conn,a["id"],addr,require_link=requires_legacy_link)
        return not FIRST._restriction_errors(checked,history,addr)
    except Exception:return False

def _already(conn,c):
    return bool(conn.execute("""SELECT 1 FROM email_outbox WHERE customer_id=?
       AND (contact_id=? OR lower(trim(COALESCE(to_addr,'')))=?) LIMIT 1""",
       (c["customer_id"],c["id"],c["email"].strip().lower())).fetchone())

def verify_pending(conn,*,limit=3,verifier=None):
    """Validate named imported business addresses before any general mailbox.

    A corporate-domain + MX check is technical evidence only, never a
    statement that the named individual still works in purchasing. Existing
    hard DNC and recipient-history guards continue to apply, as does manual
    review of every future draft.
    """
    passed=[];failed=[];checked=0
    queue=conn.execute(
        """SELECT c.* FROM contacts c JOIN customers a ON a.id=c.customer_id
           WHERE ((c.source LIKE 'LUOKE_SAVED_CONTACT:%' AND c.verify_note=?)
              OR (c.source LIKE 'External Agent API:%'
                  AND c.verify_note='external_agent_unverified_needs_research'))
             AND c.verify_result='待核验'
             AND c.is_do_not_send IN (0,1) AND a.excluded=0
             AND COALESCE(a.merged_into,'')=''
           ORDER BY CASE WHEN c.source LIKE 'External Agent API:%'
                         THEN 0 ELSE 1 END,
               CASE c.role_class WHEN '采购' THEN 0 WHEN 'R&D' THEN 1 ELSE 2 END,
               c.id LIMIT 1000""",(CARDS.HOLD,)).fetchall()
    # Fresh named imports must not be buried behind a rotating queue of
    # historic cards. Highest urgency: a CRM customer whose unapproved info@
    # draft is awaiting an independently checked, named recipient upgrade.
    # Rotate only the historical backlog for fairness.
    imported=[r for r in queue if str(r["source"]).startswith("External Agent API:")]
    historical=[r for r in queue if not str(r["source"]).startswith("External Agent API:")]
    named_history=[r for r in historical if _named(dict(r))]
    generic_history=[r for r in historical if not _named(dict(r))]
    import database_access as DB_ACCESS
    local_expr=DB_ACCESS.sql_for(
        conn,
        sqlite="lower(substr(to_addr,1,instr(to_addr,'@')-1))",
        pg="lower(split_part(to_addr,'@',1))",
    )
    urgent={r["customer_id"] for r in conn.execute(
        f"""SELECT DISTINCT customer_id FROM email_outbox
           WHERE status='awaiting_approval'
             AND approval_status='awaiting_approval'
             AND approved_at IS NULL AND sent_at IS NULL
             AND {local_expr}
                 IN ('info','contact','inquiry','enquiry','office','sales')"""
    )}
    imported.sort(key=lambda r:(
        r["customer_id"] not in urgent,
        not _named(dict(r)),
        r["id"]))
    for group in (named_history,generic_history):
        if group:
            offset=(int(time.time()//180)*max(1,int(limit)))%len(group)
            group[:]=group[offset:]+group[:offset]
    queue=imported+named_history+generic_history
    for raw in queue:
        if checked>=max(0,min(int(limit),10)):break
        c=dict(raw)
        a=conn.execute("SELECT * FROM customers WHERE id=?",(c["customer_id"],)).fetchone()
        if not a or not _eligible(conn,dict(a),c,pending=True,
                                  allow_general=True) or _already(conn,c):
            continue
        checked+=1
        try:
            result=(verifier or EC.check)(c["email"],check_mx=True)
        except Exception:
            continue
        mx=result.get("mx_status")
        good=(mx=="ok" and result.get("result")=="通过")
        if not good and mx!="none" and result.get("result")!="语法非法":
            continue
        current=conn.execute("SELECT * FROM contacts WHERE id=?",(c["id"],)).fetchone()
        if not current or not _eligible(conn,dict(a),dict(current),pending=True,
                                        allow_general=True):
            continue
        status="通过" if good else ("无MX" if mx=="none" else "语法非法")
        imported=str(c.get("source") or "").startswith("External Agent API:")
        original_hold=("external_agent_unverified_needs_research"
                       if imported else CARDS.HOLD)
        note=(("具名导入来源+同公司域名+MX通过；现任职及采购职责未核实，需人工审批"
               if imported else "历史联系人邮箱+独立MX通过；不代表现任职或采购职责，需人工审批")
              if good else "独立邮箱核验失败，禁止发送")
        update=conn.execute(
            """UPDATE contacts SET verify_result=?,email_mx=?,verified_at=?,
                   is_do_not_send=?,verify_note=?
               WHERE id=? AND verify_result='待核验'
                 AND is_do_not_send IN (0,1) AND verify_note=?""",
            (status,1 if good else 0,now_str(),0 if good else 1,
             note,c["id"],original_hold))
        if update.rowcount:
            SV.log_change(conn,"contacts",c["id"],"verify_result","待核验",status,
                reason="具名联系人独立技术验证，并非在职或采购职责证明",
                actor="lanjing_parallel_person_verifier")
            if int(c.get("is_do_not_send") or 0)!=(0 if good else 1):
                SV.log_change(conn,"contacts",c["id"],"is_do_not_send",
                    int(c.get("is_do_not_send") or 0),0 if good else 1,
                    reason=("撤销纯技术暂挂，独立MX通过" if good
                            else "技术验证失败，不可发送"),
                    actor="lanjing_parallel_person_verifier")
            conn.commit()
            (passed if good else failed).append(c["id"])
    return {"ok":True,"verified":passed,"failed":failed,"checked":checked,"sent":False}


def candidates(conn,*,limit=20):
    """One recipient at a time; public company mailbox is LAST RESORT.

    Verified named recipient(s) precede general inbox. Sequential contact
    policy requires permanent delivery failure OR an actual first email and
    follow-up followed by five workdays without reply; pending or scheduled
    drafts cannot trigger fallback.
    """
    out=[];chosen=set()
    queue=[dict(row) for row in conn.execute(
        """SELECT c.* FROM contacts c JOIN customers a ON a.id=c.customer_id
           WHERE c.verify_result='通过' AND c.email_mx=1
             AND c.verified_at IS NOT NULL AND c.is_do_not_send=0
             AND a.excluded=0 AND COALESCE(a.merged_into,'')=''
           ORDER BY c.customer_id,c.id""")]
    queue.sort(key=lambda c:(
        CONTACT_PRIORITY.priority(c)[0],
        c.get("source","").startswith("External Agent API:"),
        c["customer_id"],c["id"]))
    for c in queue:
        cid=c["customer_id"]
        if cid in chosen:continue
        a=dict(conn.execute("SELECT * FROM customers WHERE id=?",
                            (cid,)).fetchone())
        if (not _eligible(conn,a,c,allow_general=not _named(c))
                or not FIRST._has_touch(conn,cid) or _already(conn,c)):
            continue
        replacement=SEQUENTIAL.decision(conn,cid,c["id"])
        if not replacement["allowed"]:continue
        if FIRST._has_customer_inbound(conn,cid):continue
        import customer_cadence_service as CAD
        if CAD._has_active_opportunity(conn,cid):continue
        if conn.execute(
            """SELECT 1 FROM tasks WHERE customer_id=? AND action=?
               AND status IN ('open','done') LIMIT 1""",
            (cid,ACTION)).fetchone():continue
        chosen.add(cid);out.append((a,c))
        if len(out)>=max(0,int(limit)):break
    return out



def prepare_batch(*,limit=2,conn=None,author=None):
    """Personal first-contact gets its own thread and human review, not SMTP."""
    own=conn is None;conn=conn or get_conn();created=[];blocked=[]
    try:
        FIRST._scope(conn)
        for a,c in candidates(conn,limit=max(1,int(limit)*8)):
            if len(created)>=max(0,min(int(limit),4)):break
            if not BUDGET.check(conn,"email",customer_id=a["id"])["allowed"]:continue
            try:
                import dispatch_dependency_state as DEP
                if author is None:
                    if DEP.historical_block(conn,a,c):
                        if DEP.note_dependency(conn,c,"historical_referral_already_completed","same_recipient_history_block"):conn.commit()
                        continue
                    wait=DEP.qev_snapshot(conn,a,c)
                    if wait:
                        if DEP.note_dependency(conn,c,wait["reason"],wait["fingerprint"]):conn.commit()
                        continue
                    if DEP.clear_dependency(conn,c):conn.commit()
                diagnostics={}
                subject,body,origin=(author(conn,a,c) if author else
                  OFFICIAL._ai_first_touch_copy(conn,a,c,parallel_recipient=True,
                                               rejection_info=diagnostics))
                if origin!="ai_provider" or not subject or not body or FIRST.copy_errors(subject,body):
                    # The underlying QEV gate may have enqueued a durable
                    # intent; commit it even when no draft is produced.
                    if str(origin).startswith("qev_") and conn.in_transaction:conn.commit()
                    blocked.append({"contact_id":c["id"],"reason":origin or "copy_policy"})
                    continue
                # The AI rejection cache may have written to this connection.
                # Do not hold an inference-time transaction across approval.
                if conn.in_transaction:conn.commit()
                conn.execute("BEGIN IMMEDIATE")
                if not any(x["id"]==c["id"] for _,x in candidates(conn,limit=500)):
                    conn.rollback();continue
                now=now_str();task_id=IdGen(conn,"tasks","TSK").next()
                conn.execute("""INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                  status,is_send,task_type,processing_state,requires_approval,note,created_at,updated_at)
                  VALUES(?,?,?,?,'waiting','B','open',0,'first_touch','awaiting_email_approval',
                  1,?,?,?)""",(task_id,a["id"],ACTION,now,
                    "公司级顺序轮换联系人；必须人工审批；证据："+
                    json.dumps(SEQUENTIAL.decision(conn,a['id'],c['id']),ensure_ascii=False),now,now))
                provider=AIP.provider_status()
                proposal={"subject":subject,"body":body,
                    "sender_binding":diagnostics.get("sender_binding"),
                    "provider":{"mode":provider.get("mode"),"effective_model":provider.get("effective_model")},
                    "prompt_version":VERSION,"audit_reason":"原邮箱永久退信或跟进后五个工作日无回复，顺序轮换；人工审批", 
                    "metadata":{"company_id":"LANJING","workflow":VERSION,
                       "sequential_replacement":True,"new_recipient_new_thread":True,
                       "corporate_mailbox_last_resort":not _named(c),
                       "buyer_product_decision":diagnostics.get("buyer_product_decision"),
                       "buyer_product_provider_strategy":diagnostics.get(
                           "buyer_product_provider_strategy"),
                       "human_approval_required":True}}
                made=AWS._create_email_draft(conn,a,c,task_id,c["id"],"new_recipient",
                    proposal,actor="lanjing_parallel_named_worker")
                if not made.get("created"):
                    blocked.append({"contact_id":c["id"],"reason":str(made.get("blocked") or "draft_gate")})
                    conn.rollback();continue
                mail=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                       (made["outbox_id"],)).fetchone())
                if (mail.get("in_reply_to") or json.loads(mail.get("references_json") or "[]")
                    or FIRST.approval_errors(conn,mail) or EOS.outbound_closing_errors(mail,conn=conn)
                    or EOS.compute_content_hash(mail)!=mail["content_hash"]):
                    conn.rollback();continue
                conn.commit()
                created.append({"customer_id":a["id"],"contact_id":c["id"],
                                "outbox_id":made["outbox_id"]})
            except Exception as exc:
                conn.rollback()
                blocked.append({"contact_id":c["id"],"reason":type(exc).__name__})
        return {"ok":True,"created":len(created),"drafts":created,
                "blocked":blocked[:10],"approved":False,"sent":False}
    finally:
        if own:conn.close()
