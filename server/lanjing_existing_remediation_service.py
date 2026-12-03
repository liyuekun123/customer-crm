"""Autonomous REMEDIATION of existing CRM accounts only.

No prospect discovery, new customer creation, e-mail drafting, contact
authorization or outbound. Internal Worker researches unknown country,
bounced-email replacement and legacy identity mismatches with public evidence.
No evidence => retry/human review, never company exclusion.
"""
from __future__ import annotations
import datetime as dt
import json
import re
from urllib.parse import urlparse

from db import IdGen, now_str, get_conn
import company_runtime_scope as SCOPE
import crm_contact_research_service as CR
import prospect_web_search as SEARCH   # read-only generic search primitive, not prospect funnel
import prospect_website_research as WEBSITE  # shared official-site reader, not prospect funnel
import lanjing_retained_product_evidence as PRODUCT_EVIDENCE
import lanjing_retained_task_scheduler as TASK_SCHEDULER

VERSION="lanjing-existing-remediation-v1"
COUNTRY="lanjing_existing_country_research"
CONTACT="lanjing_existing_contact_replacement"
IDENTITY="lanjing_existing_entity_check"
PRODUCT="lanjing_existing_product_application_research"
# Legacy legal-entity/country proof is not required for ordinary sales.
# Retain the symbolic names for historical audit only.
TYPES=(CONTACT,PRODUCT)
MAX_TASKS_PER_PLAN=80
MAX_BATCH=3
_BAD_ADDRESS=re.compile(r"\bbounce\b|\bundeliverable\b|\b5\.1\.1\b|\b5\.4\.1\b|\b550\b|\b554\b|退信|永久退信|无mx|无效邮箱|user unknown",re.I)
_RISK_COUNTRY=re.compile(r"俄罗斯|伊朗|\brussia\b|\biran\b",re.I)
_OFFICIAL_COUNTRY_NAMES={"poland":"波兰","germany":"德国","italy":"意大利",
    "south korea":"韩国","korea":"韩国","turkey":"土耳其","india":"印度",
    "mexico":"墨西哥","france":"法国","united states":"美国",
    "indonesia":"印度尼西亚","pakistan":"Pakistan","united kingdom":"英国",
    "new zealand":"新西兰","belgium":"比利时","portugal":"葡萄牙"}
_REVIEW_HISTORIC_IDS={"CUS-0096","CUS-0134","CUS-0179"}
_RESEARCHABLE_OPEN_STATUSES=("待开发","待背调","待人工审核")
_NON_OFFICIAL_HOSTS=("indiamart.com","tradeindia.com","alibaba.com","made-in-china.com",
    "linkedin.com","facebook.com","yellowpages.com","whitepages.com.au",
    "kompass.com","google.com","bing.com","wikipedia.org","panjiva.com",
    "importyeti.com","chemdmart.com","youtube.com","instagram.com")

def _directory_host(value: str) -> bool:
    host=_site_host(value)
    return any(host==d or host.endswith("."+d) for d in _NON_OFFICIAL_HOSTS)


_NEGATED_BOUNCE=re.compile(r"无退信|没有退信|未退信|no bounce|not bounced|sent successfully|成功发送",re.I)

def _documented_failed_address(reason: str) -> bool:
    text=str(reason or "").strip()
    # Some legacy 'undeliverable' categories explicitly say 'no bounce'.
    if _NEGATED_BOUNCE.search(text):return False
    return bool(_BAD_ADDRESS.search(text))


def _task(conn,customer,task_type,action,note,*,priority="B"):
    if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND task_type=? AND status IN ('open','done')",
                    (customer,task_type)).fetchone():return None
    tid=IdGen(conn,"tasks","TSK").next()
    stamp=now_str()
    conn.execute("""INSERT INTO tasks
      (id,customer_id,action,due_date,kind,priority,status,is_send,task_type,
       auto_policy,requires_approval,processing_state,created_at,updated_at,note)
      VALUES(?,?,?,?,'action',?,'open',0,?,'human_review',0,'research_due',?,?,?)""",
      (tid,customer,action,stamp,priority,task_type,stamp,stamp,note))
    return tid

def _history_bounce_customers(conn):
    """Only confidently documented invalid addresses; ambiguous legacy risks stay unclassified."""
    import customer_knowledge_service as KNOWLEDGE
    result=set()
    try:
        read=KNOWLEDGE._connect()
        try:
            rows=read.execute(
              """SELECT customer_identity_id,reason FROM contact_restrictions
                 WHERE channel='email' AND severity='hard_block'""").fetchall()
        finally: read.close()
        ids={str(r["customer_identity_id"])[4:] for r in rows
             if _documented_failed_address(str(r["reason"] or "")) and
             str(r["customer_identity_id"]).startswith("KID:")}
        for row in conn.execute(
             """SELECT l.lanjing_customer_id,l.legacy_customer_id FROM lanjing_history_links l
                JOIN customers c ON c.id=l.lanjing_customer_id
                WHERE c.excluded=0 AND COALESCE(c.merged_into,'')='' """):
            if row["legacy_customer_id"] in ids:result.add(row["lanjing_customer_id"])
    except Exception:
        pass  # no additional contact action when historical knowledge is unavailable
    return result

def candidates(conn):
    rows=[dict(r) for r in conn.execute(
      """SELECT id,name,country,domain,status,excluded,merged_into,customer_type
         FROM customers WHERE COALESCE(merged_into,'')='' ORDER BY id""")]
    recorded_bounced=set(
      r["customer_id"] for r in conn.execute(
        """SELECT DISTINCT customer_id FROM contacts WHERE customer_id IS NOT NULL AND
           (verify_result IN ('退信','无MX','语法非法') OR email_status='bounce')"""))
    recorded_bounced.update(r["customer_id"] for r in conn.execute(
        "SELECT DISTINCT customer_id FROM email_bounces WHERE customer_id IS NOT NULL"))
    recorded_bounced.update(_history_bounce_customers(conn))
    # Replenish previously opened retained accounts with no next action.
    # Do not mistake the 177 historical business cards for verified contacts.
    dormant=set()
    for r in conn.execute(
        """SELECT c.id FROM customers c
           WHERE c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND c.status='待开发'
             AND NOT EXISTS(SELECT 1 FROM tasks t
                            WHERE t.customer_id=c.id AND t.status='open')
             AND NOT EXISTS(SELECT 1 FROM email_outbox e
                            WHERE e.customer_id=c.id AND e.status NOT IN
                                 ('cancelled','delivery_unconfirmed'))
             AND NOT EXISTS(SELECT 1 FROM whatsapp_outbox w
                            WHERE w.customer_id=c.id AND w.status NOT IN
                                 ('cancelled','failed'))
             AND NOT EXISTS(SELECT 1 FROM contacts ct
                            WHERE ct.customer_id=c.id AND ct.is_do_not_send=0
                              AND ct.verify_result='通过' AND ct.email_mx=1
                              AND ct.verified_at IS NOT NULL)
           ORDER BY c.id"""
    ):
        dormant.add(r["id"])
    import database_access as DB_ACCESS
    cross_domain=set()
    if DB_ACCESS.table_exists(conn,"lanjing_legacy_contact_sync_audit"):
        cross_domain={x[0] for x in conn.execute("SELECT DISTINCT customer_id FROM lanjing_legacy_contact_sync_audit WHERE outcome='review_cross_domain'")}
    result=[]
    for c in rows:
        cid=c["id"]
        # Do not generate legacy legal-entity or country confirmation tasks.
        # Customer contact verification, do-not-send and actual transaction
        # compliance remain independent.
        if (cid in recorded_bounced or cid=="CUS-0039") and not c["excluded"] and c["status"] in _RESEARCHABLE_OPEN_STATUSES:
            if _RISK_COUNTRY.search(str(c["country"] or "")):continue
            result.append((c,CONTACT,"核查历史邮箱限制并寻找可靠官网采购联系人",
                           "保留已确认禁发地址；区分真实退信与未核验，查验官网新邮箱，仅加入待核验联系人，不批准、不发送。","A"))
        elif cid in dormant and not _RISK_COUNTRY.search(str(c["country"] or "")):
            result.append((c,CONTACT,
                           "存量客户无下一步：核实官网及可用采购联系人",
                           "旧名片未核验不能直接发信；Worker 搜索已有客户官方渠道，"
                           "保留原禁发；查到联系人需独立核验并进入人工邮件审批。","A"))
        if (not c["excluded"] and c["status"]=="待开发"
                and cid not in dormant and c["country"]
                and not _RISK_COUNTRY.search(str(c["country"]))
                and c.get("domain") and not _directory_host(c["domain"])
                and conn.execute(
                  """SELECT 1 FROM contacts WHERE customer_id=? AND
                     verify_result='通过' AND is_do_not_send=0 AND email_mx=1
                     AND verified_at IS NOT NULL LIMIT 1""",(cid,)).fetchone()
                and not conn.execute(
                  "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
                  (cid,)).fetchone()
                and not conn.execute(
                  "SELECT 1 FROM email_outbox WHERE customer_id=? AND status IN "
                  "('sent','scheduled','awaiting_approval','delivery_unconfirmed') LIMIT 1",
                  (cid,)).fetchone()
                and not (DB_ACCESS.table_exists(conn,"lanjing_retained_product_evidence")
                      and conn.execute("SELECT 1 FROM lanjing_retained_product_evidence "
                          "WHERE customer_id=? LIMIT 1",(cid,)).fetchone())):
            result.append((c,PRODUCT,
                "自主核实客户官网产品及应用领域，形成澜晶助剂匹配证据",
                "仅保存原站页面+品类/产品词命中；不推断客户采购型号、数量或需求。"
                "无明确产品时保持研究，不自动生成开发邮件。","B"))
    return result

def plan(conn,*,apply=False,limit=MAX_TASKS_PER_PLAN):
    output=[]
    limit=max(1,min(int(limit),MAX_TASKS_PER_PLAN))
    for c,kind,action,note,priority in candidates(conn):
        if len(output)>=limit:break
        if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND task_type=? AND status IN ('open','done')",
                        (c["id"],kind)).fetchone():continue
        # A newly recovered account must not gain competing human/research tasks.
        if kind in (CONTACT,PRODUCT) and conn.execute(
            "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
            (c["id"],)).fetchone():continue
        if apply:
            tid=_task(conn,c["id"],kind,action,note,priority=priority)
        else:tid=None
        output.append({"id":c["id"],"name":c["name"],"kind":kind,"task_id":tid})
    if apply:conn.commit()
    return {"version":VERSION,"created_count":len(output) if apply else 0,
            "candidates":output,"scheduled":bool(apply),"sent":False}

def supply_snapshot(conn) -> dict:
    """Read-only cohort counters for false-idle and contact quality audits."""
    base=("FROM customers c WHERE c.excluded=0 "
          "AND COALESCE(c.merged_into,'')='' AND c.status='待开发'")
    unassigned=(" AND NOT EXISTS(SELECT 1 FROM tasks t "
                "WHERE t.customer_id=c.id AND t.status='open')")
    safe_contact=("SELECT 1 FROM contacts ct WHERE ct.customer_id=c.id "
                  "AND ct.is_do_not_send=0 AND ct.verify_result='通过' "
                  "AND ct.email_mx=1 AND ct.verified_at IS NOT NULL")
    scalar=lambda sql:conn.execute(sql).fetchone()[0]
    public_mail=(" AND EXISTS(SELECT 1 FROM contacts ct "
                 "WHERE ct.customer_id=c.id AND "
                 "(lower(ct.email) LIKE 'info@%' "
                 "OR lower(ct.email) LIKE 'sales@%' "
                 "OR lower(ct.email) LIKE 'contact@%' "
                 "OR lower(ct.email) LIKE 'purchas%@%' "
                 "OR lower(ct.email) LIKE 'sourcing@%'))")
    grounded_buyer=(" AND EXISTS(SELECT 1 FROM lanjing_retained_ai_fit_audit a "
                    "WHERE a.customer_id=c.id AND a.decision='relevant_buyer' "
                    "AND a.provider_status='grounded' AND a.model_confidence>=0.8)")
    import database_access as DB_ACCESS
    now_local = DB_ACCESS.sql_for(
        conn,
        sqlite="datetime('now','localtime')",
        pg="to_char(now() AT TIME ZONE 'Asia/Shanghai','YYYY-MM-DD HH24:MI:SS')",
    )
    return {
        "open_waiting_development":scalar("SELECT COUNT(*) "+base),
        "with_published_or_historical_gateway":scalar(
            "SELECT COUNT(*) "+base+public_mail),
        "without_verified_contact":scalar(
            "SELECT COUNT(*) "+base+" AND NOT EXISTS("+safe_contact+")"),
        "with_gateway_but_not_verified":scalar(
            "SELECT COUNT(*) "+base+public_mail+
            " AND NOT EXISTS("+safe_contact+")"),
        "ai_grounded_buyer_candidate":(
            scalar("SELECT COUNT(*) "+base+grounded_buyer)
            if DB_ACCESS.table_exists(conn,"lanjing_retained_ai_fit_audit") else 0),
        "research_exhausted_human_review":scalar(
            "SELECT COUNT(DISTINCT customer_id) FROM tasks "
            "WHERE task_type='lanjing_existing_contact_replacement' "
            "AND status='open' AND processing_state='needs_human'"),
        "official_gateway_preflight_due":scalar(
            "SELECT COUNT(DISTINCT t.customer_id) FROM tasks t "
            "JOIN contacts ct ON ct.customer_id=t.customer_id "
            "WHERE t.task_type='lanjing_existing_contact_replacement' "
            "AND t.status='open' AND t.due_date<="+now_local+" "
            "AND ct.source LIKE 'Agent官网研究:%' AND "
            "ct.verify_result='待核验' AND ct.is_do_not_send IN (0,1) "
            "AND ct.verify_note='"+CR.PENDING_VERIFY_NOTE+"'"),
        "without_open_task":scalar("SELECT COUNT(*) "+base+unassigned),
        "without_open_task_or_verified_contact":scalar(
            "SELECT COUNT(*) "+base+unassigned+
            " AND NOT EXISTS("+safe_contact+")"),
        "without_open_task_but_verified_contact":scalar(
            "SELECT COUNT(*) "+base+unassigned+
            " AND EXISTS("+safe_contact+")"),
        "worker_contact_recovery_queue":scalar(
            "SELECT COUNT(*) FROM tasks WHERE status='open' "
            "AND task_type='lanjing_existing_contact_replacement'"),
        "worker_recovery_due":conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='open' "
            "AND task_type='lanjing_existing_contact_replacement' "
            "AND due_date<=?",(now_str(),)).fetchone()[0],
        "worker_product_evidence_queue":scalar(
            "SELECT COUNT(*) FROM tasks WHERE status='open' "
            "AND task_type='lanjing_existing_product_application_research'"),
        "worker_all_due":conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_type IN (?,?) "
            "AND status='open' AND due_date<=?",
            (*TYPES,now_str())).fetchone()[0],
        "worker_daily_limit":TASK_SCHEDULER.daily_max(),
        "worker_executed_today":TASK_SCHEDULER.used_today(conn,now_str()),
        "product_evidence_count":(
            scalar("SELECT COUNT(*) FROM lanjing_retained_product_evidence")
            if DB_ACCESS.table_exists(conn,"lanjing_retained_product_evidence")
            else 0),
        "outbound_created":False,
    }


def _site_host(url):
    try:
        s=url if "://" in url else "https://"+url
        return (urlparse(s).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""

def _research_public_company(customer,*,searcher=None,site_research=None):
    """Read-only public evidence. No guessing country from names, TLDs or phone."""
    finder=searcher or SEARCH.search
    name=str(customer["name"] or "").strip()
    if len(name)<5 or name in {"见本","N/A","unknown"}:
        return {"status":"identity_insufficient","evidence":[]}
    links=[]
    queries=[f'"{name}" official company headquarters contact']
    if customer.get("domain"):queries.insert(0,f'"{name}" "{_site_host(customer["domain"])}" official address')
    for q in queries[:2]:
        try:
            rows=finder(q,limit=4)
            for r in (rows or [])[:4]:
                url=str(r.get("url") or "")
                if not url.startswith("https://"):continue
                # Untrusted search excerpts are discovery signals, never country proof.
                links.append({"url":url,"title":str(r.get("title") or "")[:150],
                              "excerpt":str(r.get("description") or "")[:260]})
        except Exception as exc:
            links.append({"error":type(exc).__name__})
    result={"status":"needs_official_country_confirmation","evidence":links[:8]}
    domain=str(customer.get("domain") or "").strip()
    if not domain:return result
    try:
        pages=(site_research or WEBSITE.research_website)(domain,[],max_pages=3).get("pages") or []
    except Exception as exc:
        return {**result,"site_error":type(exc).__name__}
    safe_host=_site_host(domain)
    matched=[]
    first_party_pages=[]
    for page in pages[:3]:
        url=str(page.get("url") or "")
        host=_site_host(url)
        if host!=safe_host and not host.endswith("."+safe_host):continue
        raw=" ".join(str(page.get("text") or "").split())
        first_party_pages.append({"source_url":url,"excerpt":raw[:1600]})
        # Only direct, first-party contact/address page snippets may be tagged.
        if not any(t in (str(page.get("page_type") or "")+" "+url).lower()
                   for t in ("contact","about","location","homepage")):continue
        for english,cn in _OFFICIAL_COUNTRY_NAMES.items():
            if re.search(r"\b"+re.escape(english)+r"\b",raw,re.I):
                matched.append({"candidate_country":cn,"source_url":url,
                                "excerpt":raw[:450],"evidence_level":"official_site_candidate_not_confirmed"})
    return {**result,"status":"country_evidence_for_review" if matched else result["status"],
            "official_country_candidates":matched[:6],
            "official_evidence":first_party_pages[:3]}


def _official_homepage_from_search(customer,search_result,*,site_research=None):
    """Evidence-confirm a missing website; NEVER trust a search title alone."""
    name=str(customer.get("name") or "").casefold()
    words=[w for w in re.findall(r"[a-z0-9]{2,}",name)
           if w not in {"co","ltd","limited","inc","corp","corporation",
                        "company","sa","srl","llc","the","group"}]
    identity=" ".join(words)
    cjk=re.sub(r"\s+","",name) if re.search(r"[\u4e00-\u9fff]",name) else ""
    if not ((len(words)>=2 and len(identity)>=8) or len(cjk)>=5):
        return None
    finder=site_research or WEBSITE.research_website
    seen=set()
    for lead in (search_result.get("evidence") or [])[:6]:
        url=str(lead.get("url") or "")
        host=_site_host(url)
        if (not url.startswith("https://") or not host or
                _directory_host(url) or host in seen):
            continue
        seen.add(host)
        if len(seen)>2:break
        try:result=finder(url,[],max_pages=2)
        except Exception:continue
        verified=[]
        for page in (result.get("pages") or [])[:2]:
            source_url=str(page.get("url") or "")
            source_host=_site_host(source_url)
            if source_host!=host and not source_host.endswith("."+host):
                continue
            # A directory may mention the exact legal name in a /supplier/
            # subpage. Require the candidate company's own HOME page.
            path=urlparse(source_url).path.rstrip("/").lower()
            if (str(page.get("page_type") or "")!="homepage"
                    or path not in ("","/index","/index.html","/index.php")):
                continue
            raw=" ".join(str(page.get("text") or "").split())
            if len(raw)<120:continue
            normalized=" ".join(re.findall(r"[a-z0-9]{2,}",raw.casefold()))
            match=(identity and identity in normalized) or (
                cjk and cjk in re.sub(r"\s+","",raw.casefold()))
            if match:
                verified.append({"source_url":source_url,"excerpt":raw[:1000]})
        if verified:
            return {"domain":host,"identity_evidence":verified[:2],
                    "status":"official_identity_confirmed"}
    return None

def repair_false_contact_completion(conn, *,apply=False,limit=30):
    """Restore automatic follow-up for research closed on unverified leads.

    Limited to the old Worker evidence-complete state. Human decisions,
    customer state, product research and explicit opt-outs are untouched.
    Not resetting last_worker_at also preserves today's used research budget.
    """
    rows=[dict(r) for r in conn.execute(
        """SELECT t.id,t.customer_id FROM tasks t JOIN customers c
             ON c.id=t.customer_id
           WHERE t.task_type=? AND t.status='done' AND
                 t.processing_state='research_evidence_ready' AND t.is_send=0
             AND t.note LIKE '%Worker公开证据：%'
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND c.status NOT IN ('暂停','停止联系','不再开发','无效联系人','终止开发','排除','禁联')
             AND NOT EXISTS (
               SELECT 1 FROM contacts ct WHERE ct.customer_id=t.customer_id
                 AND ct.verify_result='通过' AND ct.email_mx=1
                 AND ct.is_do_not_send=0 AND ct.verified_at IS NOT NULL)
           ORDER BY t.last_worker_at DESC,t.id LIMIT ?""",
        (CONTACT,max(1,min(int(limit),50))))]
    if apply and rows:
        future=(dt.datetime.now()+dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
        for row in rows:
            conn.execute(
              """UPDATE tasks SET status='open',processing_state='research_retry',
                  is_send=0,due_date=?,updated_at=?,
                  note=note||? WHERE id=? AND status='done'
                  AND processing_state='research_evidence_ready'""",
              (future,now_str(),"\\nCRM复核：官网候选邮箱未通过独立验证，"
               "原研究成功标记不成立；转为自主核验任务，未发送。",
               row["id"]))
        conn.commit()
    return {"count":len(rows),"applied":bool(apply and rows),
            "outbound_created":False}


def _verify_staged_contact_for_recovery(conn,task):
    """Independent MX + Luoke suppression check; NO website lookup."""
    import lanjing_development_activation_service as WARM
    pending=list(conn.execute(
        """SELECT id,role_class,email FROM contacts WHERE customer_id=?
           AND source LIKE ? AND verify_result='待核验'
           AND is_do_not_send IN (0,1) AND verify_note=?
           ORDER BY CASE
              WHEN role_class IN ('采购','R&D','老板') THEN 0
              WHEN lower(email) LIKE 'purchas%@%' OR
                   lower(email) LIKE 'sourcing@%' OR
                   lower(email) LIKE 'procurement@%' THEN 1
              WHEN lower(email) LIKE 'info@%' OR
                   lower(email) LIKE 'contact@%' OR
                   lower(email) LIKE 'office@%' THEN 2
              WHEN lower(email) LIKE 'sales@%' THEN 3
              ELSE 4 END,id LIMIT 3""",
        (task["customer_id"],CR.SOURCE_PREFIX+":%",CR.PENDING_VERIFY_NOTE)))
    if not pending:
        return None
    outcomes=[]
    for row in pending:
        check=WARM._verify_staged(conn,row["id"])
        if check.get("ready"):
            return {"status":("verified_procurement_contact" if row["role_class"] in
                                ("采购","R&D","老板") else
                                "verified_company_gateway_only"),
                    "verified_contact_count":1,
                    "verified_named_buyer_count":int(row["role_class"] in
                                                      ("采购","R&D","老板")),
                    "independent_mx":True,"human_outbound_approval_required":True}
        outcomes.append(str(check.get("blocked") or "unverified"))
    return {"status":"candidate_verification_pending",
            "verified_contact_count":0,
            "preflight_outcomes":outcomes,"human_outbound_approval_required":True}


def auto_verify_stalled_official_mailboxes(conn, *, limit=3,owner_user_id=None):
    """Autonomously retry technical email validation on already-saved sources.

    No website lookup, guessing, AI call, SMTP probe, draft or send. A genuine
    suppression remains blocked. A historical 'no MX' can be rechecked after
    30 days, while DNS outages get a 6-hour cooldown. Previous research retry
    counts are never reset to manufacture new acquisition activity.
    """
    import lanjing_development_activation_service as WARM
    import services as SV
    cutoff=(dt.datetime.now()-dt.timedelta(days=30)).strftime(
        "%Y-%m-%d %H:%M:%S")
    stamp=now_str()
    owner_filter=" AND c.owner_user_id=?" if owner_user_id else ""
    rows=conn.execute(
        """SELECT t.id task_id,t.customer_id,t.processing_state,
                  ct.id contact_id,ct.verify_result,ct.verify_note,ct.verified_at
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           JOIN contacts ct ON ct.customer_id=t.customer_id
           WHERE t.task_type=? AND t.status='open'
             AND t.processing_state IN ('needs_human','contact_verify_cooldown')
             AND (t.next_worker_at IS NULL OR t.next_worker_at<=?)
             AND c.status='待开发' AND c.excluded=0
             AND COALESCE(c.merged_into,'')=''
             AND ct.source LIKE ?
             AND ((ct.verify_result='待核验' AND ct.is_do_not_send IN (0,1)
                   AND ct.verify_note=?)
               OR (ct.verify_result='无MX' AND ct.is_do_not_send=1
                   AND ct.verify_note IN (?,?)))
           """+owner_filter+"""
           ORDER BY t.updated_at,ct.id LIMIT ?""",
        (CONTACT,stamp,CR.SOURCE_PREFIX+":%",CR.PENDING_VERIFY_NOTE,
         "邮箱 MX 不可达，请更换有效联系人",WARM.NO_MX_RECHECKED_NOTE,
         *((owner_user_id,) if owner_user_id else ()),
         max(0,min(int(limit),5))*5),
    ).fetchall()
    output=[];visited=set()
    for row in rows:
        if row["task_id"] in visited:continue
        visited.add(row["task_id"])
        old_mx=row["verify_result"]=="无MX"
        if (old_mx and row["verified_at"] and row["verified_at"]>cutoff
                and row["verify_note"]==WARM.NO_MX_RECHECKED_NOTE):
            # Past MX absence is not an opt-out; do not burn DNS calls every
            # cycle. Keep it in an automatic technical review schedule.
            next_at=(dt.datetime.strptime(row["verified_at"][:19],
                     "%Y-%m-%d %H:%M:%S")+dt.timedelta(days=30)).strftime(
                     "%Y-%m-%d %H:%M:%S")
            check={"ready":False,"blocked":"no_mx_cooldown"}
        else:
            check=WARM._verify_staged(
                conn,row["contact_id"],recheck_technical_no_mx=old_mx)
            blocked=check.get("blocked") or ""
            hours=6 if blocked in ("mx_lookup_transient","mx_inconclusive") or (
                        blocked.startswith("mx_verification_unavailable")) else 720
            next_at=(dt.datetime.now()+dt.timedelta(hours=hours)).strftime(
                "%Y-%m-%d %H:%M:%S")
        ready=bool(check.get("ready"))
        real_suppression=check.get("blocked") in (
            "history_or_contact_suppression","human_opt_out_history",
            "explicit_do_not_send")
        if real_suppression:
            # A past explicit hard block for this exact recipient is not a DNS
            # problem and cannot be healed by recurring MX lookups. Suspend
            # the technical retry and wait for NEW first-party evidence.
            # Existing resume_paused_on_source_change will reopen on change.
            source_hash=_source_fingerprint(conn,row["customer_id"])
            existing=conn.execute(
                "SELECT policy_json FROM tasks WHERE id=?",(row["task_id"],)
            ).fetchone()
            try:policy=json.loads(existing["policy_json"] or "{}")
            except (ValueError,TypeError):policy={}
            if not isinstance(policy,dict):policy={}
            policy.update({
                "retained_research_source_hash":source_hash,
                "retained_research_paused_reason":"recipient_historical_hard_block",
            })
            conn.execute(
                """UPDATE tasks SET processing_state='research_paused_no_new_evidence',
                   next_worker_at=NULL,auto_policy='worker_verification',
                   policy_json=?,updated_at=?,last_worker_at=?
                   WHERE id=? AND status='open'
                     AND processing_state IN ('needs_human','contact_verify_cooldown')""",
                (json.dumps(policy,ensure_ascii=False),stamp,stamp,row["task_id"]))
        elif ready:
            conn.execute(
                """UPDATE tasks SET status='done',processing_state='research_evidence_ready',
                   done_at=?,updated_at=?,last_worker_at=?,next_worker_at=NULL
                   WHERE id=? AND status='open'
                     AND processing_state IN ('needs_human','contact_verify_cooldown')""",
                (stamp,stamp,stamp,row["task_id"]))
        else:
            conn.execute(
                """UPDATE tasks SET processing_state='contact_verify_cooldown',
                   next_worker_at=?,due_date=?,updated_at=?,last_worker_at=?,
                   auto_policy='worker_verification'
                   WHERE id=? AND status='open'
                     AND processing_state IN ('needs_human','contact_verify_cooldown')""",
                (next_at,next_at,stamp,stamp,row["task_id"]))
        SV.log_change(
            conn,"tasks",row["task_id"],"processing_state",
            row["processing_state"],
            ("research_paused_no_new_evidence" if real_suppression else
             "research_evidence_ready" if ready else "contact_verify_cooldown"),
            reason=("Worker 自主核验已保存的官网邮箱；"
                    + ("已有真实收件人历史禁联，自动搁置等待新官网证据；不再反复查旧地址"
                       if real_suppression else
                       "核验通过，仍需人工批准外发" if ready
                       else "技术阻塞："+str(check.get("blocked") or "unverified")+
                       "；自动复查 "+next_at+"；禁发保持有效")),
            actor="lanjing_official_email_verification_worker")
        conn.commit()
        output.append({"task_id":row["task_id"],
                       "contact_id":row["contact_id"],"ready":ready,
                       "blocked":None if ready else check.get("blocked"),
                       "next_check":None if ready or real_suppression else next_at})
        if len(output)>=max(0,min(int(limit),5)):break
    return {"checked":len(output),"verified":sum(x["ready"] for x in output),
            "items":output,"sent":False,"draft_created":False}


def _ai_semantic_evidence_review(task,research):
    """Advisory CRM Provider review; no AI-generated contact or send permission."""
    pages=list(research.get("official_evidence") or [])[:4]
    if not pages:
        return {"status":"no_official_evidence","called":False}
    import email_ai_provider as AIP
    if AIP.quota_wait_state("classify_prospect_relevance_v1"):
        return {"status":"provider_quota_wait","called":False}
    status=AIP.provider_status()
    if not status.get("callable") or status.get("mode")=="fake":
        return {"status":"provider_unavailable","called":False}
    context={
      "company_id":"LANJING",
      "customer_id":task.get("customer_id"),
      "task_id":task.get("id"),
      "task":{"task_type":task.get("task_type"),"action":task.get("action"),
              "objective":"Assess actual buyer relevance, company identity and "
                          "next research decision with routed expert skills and Jev "
                          "where a narrow semantic decision is needed."},
      "prospect":{"company_name":task.get("name"),"domain":task.get("domain"),
                  "country":task.get("country"),
                  "company_type":task.get("customer_type")},
      "official_evidence":pages,"research_sources":pages,
      "strategy":{"stage":"retained_customer_research","outbound":False},
      "constraints":["Cite exact quoted first-party evidence, not search snippets.",
                     "Do not invent company purchases, personal contacts, grades "
                     "or imported quantities.",
                     "Advisory only; suppressions and send gate unchanged."]
    }
    try:
        reply=AIP.classify_prospect(context)
        refs=[]
        for ref in reply.get("evidence_refs") or []:
            url=str(ref.get("source_url") or "")
            q=str(ref.get("excerpt") or "").strip()
            if len(q)<12:continue
            if any(url==p.get("source_url") and q.casefold() in
                   str(p.get("excerpt") or "").casefold() for p in pages):
                refs.append({"source_url":url,"excerpt":q[:180]})
        return {"status":"reviewed" if refs else "needs_source_anchoring",
                "called":True,"advisory_only":True,
                "decision":str(reply.get("decision") or "uncertain"),
                "confidence":float(reply.get("confidence") or 0),
                "reason":str(reply.get("reason") or "")[:600],
                "grounded_evidence_refs":refs[:3]}
    except AIP.ProviderQuotaError:
        return {"status":"provider_quota_wait","called":False}
    except Exception as exc:
        return {"status":"provider_error","called":True,
                "error_kind":type(exc).__name__,"advisory_only":True}


def _contact_next_action(task, research, attempt):
    """AI-evidence-aware next route; NEVER grants recipient or send permission."""
    if int(research.get("verified_contact_count") or
           research.get("verified_historical_contact_count") or 0)>0:
        return "commercial_gate"
    if (int(research.get("pending_research_candidate_count") or 0)>0
            or (research.get("contact_preflight") or {}).get("status")
                == "candidate_verification_pending"):
        return "verify_official_referral_or_buyer"
    review=research.get("ai_semantic_review") or {}
    if (review.get("status")=="reviewed" and
            review.get("decision")=="nonbuyer" and
            float(review.get("confidence") or 0)>=0.85 and
            review.get("grounded_evidence_refs")):
        return "pause_low_fit_review"
    if not str(task.get("domain") or "").strip():
        return "confirm_official_identity"
    if attempt>=3:
        return "exhausted_official_channels_review"
    # With grounded buyer relevance, the priority is named procurement;
    # otherwise allow real company gateways as a referral step.
    return ("find_named_buyer_then_official_gateway"
            if review.get("status")=="reviewed"
               and review.get("decision")=="relevant_buyer"
            else "find_verified_official_gateway")


def _source_fingerprint(conn,customer_id):
    """Stable first-party facts: timestamps alone don't justify re-search."""
    import hashlib
    customer=conn.execute("""SELECT domain,country,customer_type,profile_md,
                              notes,excluded,merged_into FROM customers
                              WHERE id=?""",(customer_id,)).fetchone()
    contacts=conn.execute("""SELECT email,name,role,role_class,source,
                                    verify_result,verified_at,email_mx,is_do_not_send
         FROM contacts WHERE customer_id=? ORDER BY id""",(customer_id,)).fetchall()
    import database_access as DB_ACCESS
    evidence=[]
    if DB_ACCESS.table_exists(conn,"lanjing_retained_product_evidence"):
        cols=DB_ACCESS.table_columns(conn,"lanjing_retained_product_evidence")
        if "customer_id" in cols:
            order_col="evidence_id" if "evidence_id" in cols else DB_ACCESS.sql_for(conn,sqlite="rowid",pg="1")
            evidence=[tuple(x) for x in conn.execute(
                f"SELECT * FROM lanjing_retained_product_evidence "
                f"WHERE customer_id=? ORDER BY {order_col}",(customer_id,))]
    text=json.dumps({"company":tuple(customer) if customer else None,
        "contacts":[tuple(x) for x in contacts],"product_evidence":evidence},
        sort_keys=True,ensure_ascii=False,default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def auto_pause_exhausted_contact_research(conn, *, owner_user_id=None, limit=12):
    """Remove stale 'human' escalation for exhausted *internal* contact research.

    This is NOT a new human verification decision. The worker simply records
    the exact first-party evidence fingerprint and waits for new evidence.
    It never authorizes recipients, resets retries or invokes the Provider.
    """
    import services as SV
    owner_filter=" AND c.owner_user_id=?" if owner_user_id else ""
    rows=conn.execute(
        """SELECT t.id,t.customer_id,t.policy_json,t.processing_state
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.task_type=? AND t.status='open'
             AND t.processing_state='needs_human'
             AND t.attempt_index>=3 AND t.requires_approval=0
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
           """+owner_filter+"""
           ORDER BY t.updated_at,t.id LIMIT ?""",
        (CONTACT,*((owner_user_id,) if owner_user_id else ()),
         max(0,min(120,int(limit)*5)))).fetchall()
    changed=[]
    for row in rows:
        try:policy=json.loads(row["policy_json"] or "{}")
        except (ValueError,TypeError):policy={}
        if not isinstance(policy,dict) or policy.get(
                "retained_agent_next_action")!="exhausted_official_channels_review":
            continue
        policy.update({
            "retained_research_source_hash":_source_fingerprint(
                conn,row["customer_id"]),
            "retained_research_paused_reason":"official_channels_exhausted",
        })
        stamp=now_str()
        updated=conn.execute(
            """UPDATE tasks SET processing_state='research_paused_no_new_evidence',
               policy_json=?,auto_policy='worker_evidence_watch',
               next_worker_at=NULL,updated_at=?
               WHERE id=? AND status='open' AND processing_state='needs_human'
                 AND attempt_index>=3 AND requires_approval=0""",
            (json.dumps(policy,ensure_ascii=False),stamp,row["id"]),
        ).rowcount
        if not updated:continue
        SV.log_change(
            conn,"tasks",row["id"],"processing_state","needs_human",
            "research_paused_no_new_evidence",
            reason=("Worker 已完成有界官网/联系人调查，当前没有足够新的一手证据；"
                    "自动搁置并保留历史，来源实质变化时自行恢复研究；"
                    "不要求人工核验、不更改禁联或发信权限"),
            actor="lanjing_retained_exhausted_research_worker")
        conn.commit()
        changed.append(row["id"])
        if len(changed)>=max(0,min(120,int(limit))):break
    return {"paused":len(changed),"task_ids":changed,"sent":False,
            "approved":False,"outbox_created":False}


def resume_paused_on_source_change(conn,*,limit=60,owner_user_id=None):
    """A paused research lead only reopens after new confirmed source facts."""
    changed=[]
    owner_filter=" AND c.owner_user_id=?" if owner_user_id else ""
    rows=conn.execute(
        """SELECT t.id,t.customer_id,t.policy_json FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open' AND t.task_type IN (?,?)
             AND t.processing_state='research_paused_no_new_evidence'
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND c.status NOT IN ('暂停','停止联系','不再开发','无效联系人','终止开发','排除','禁联')
           """+owner_filter+"""
           ORDER BY t.id LIMIT ?""",
        (*TYPES,*((owner_user_id,) if owner_user_id else ()),
         max(0,min(limit,200)))).fetchall()
    for task in rows:
        try:policy=json.loads(task["policy_json"] or "{}")
        except (ValueError,TypeError):policy={}
        old=policy.get("retained_research_source_hash")
        if not old or old==_source_fingerprint(conn,task["customer_id"]):
            continue
        policy["retained_research_source_hash"]=_source_fingerprint(
            conn,task["customer_id"])
        conn.execute("""UPDATE tasks SET processing_state='research_due',
             attempt_index=0,due_date=?,updated_at=?,policy_json=?,
             note=COALESCE(note,'')||?
             WHERE id=? AND processing_state='research_paused_no_new_evidence'""",
             (now_str(),now_str(),json.dumps(policy,ensure_ascii=False),
              "\n客户/联系人/产品原始证据发生实质变化，恢复有限次数核验。",
              task["id"]))
        changed.append(task["id"])
    if changed:conn.commit()
    return {"resumed":len(changed),"task_ids":changed[:12]}


def resume_paused_on_periodic_due(conn,*,limit=5,owner_user_id=None,now=None):
    """Recheck exhausted source research when its existing 30-day date arrives.

    This is ONE bounded new-source investigation, not an attempt-cap reset or
    sender authorization. With no new evidence, the existing research Worker
    returns to its 30-day evidence watch; substantive source changes still
    use resume_paused_on_source_change and restart the full retry sequence.
    """
    import os
    import notification_service as NS
    import services as SV

    if os.getenv("CRM_LANJING_RETAINED_RESEARCH_PERIODIC_RECHECK_ENABLED", "0") != "1":
        return {"enabled":False,"resumed":0,"task_ids":[]}
    stamp=(now.strftime("%Y-%m-%d %H:%M:%S")
           if hasattr(now,"strftime") else str(now or now_str()))
    # Bound each admission batch, not the number of accounts that may be
    # rechecked in a calendar day. The original 30-day state/due-date gate
    # and single remaining attempt still prevent repeated research.
    quota=max(0,min(int(limit),5))
    if not quota:
        return {"enabled":True,"resumed":0,"daily_limit":None,
                "batch_limit":quota,"task_ids":[]}
    owner_filter=" AND c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)" if owner_user_id else ""
    rows=conn.execute("""SELECT t.id,t.customer_id,t.task_type,t.policy_json,
                              t.due_date,t.attempt_index
        FROM tasks t JOIN customers c ON c.id=t.customer_id
        WHERE t.status='open' AND t.task_type IN (?,?)
          AND t.processing_state='research_paused_no_new_evidence'
          AND t.attempt_index>=3 AND t.due_date<=?
          AND COALESCE(t.worker_state,'')<>'needs_human'
          AND COALESCE(t.claimed_by,'')=''
          AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
          AND c.status NOT IN ('暂停','停止联系','不再开发','无效联系人','终止开发','排除','禁联')
        """+owner_filter+""" ORDER BY t.due_date,t.id LIMIT ?""",
        (*TYPES,stamp,*((owner_user_id,owner_user_id) if owner_user_id else ()),quota*3)).fetchall()
    changed=[]
    for task in rows:
        try:policy=json.loads(task["policy_json"] or "{}")
        except (ValueError,TypeError):policy={}
        if not isinstance(policy,dict):continue
        old=policy.get("retained_research_source_hash")
        if not old or old!=_source_fingerprint(conn,task["customer_id"]):
            # Changed facts are resumed separately with full normal retries.
            continue
        if policy.get("retained_research_paused_reason") not in {
                "no_new_verifiable_source_after_three_attempts",
                "official_channels_exhausted",
                "recipient_historical_hard_block"}:
            continue
        cur=conn.execute("""UPDATE tasks
            SET processing_state='research_due',attempt_index=2,due_date=?,
                next_worker_at=NULL,updated_at=?,worker_state='pending',
                note=COALESCE(note,'')||?
            WHERE id=? AND status='open'
              AND processing_state='research_paused_no_new_evidence'
              AND attempt_index>=3 AND due_date<=?
              AND COALESCE(worker_state,'')<>'needs_human'
              AND COALESCE(claimed_by,'')=''""",
            (stamp,stamp,"\n30天低频重新核验新的官网/采购/产品一手来源；"
                         "本轮最多再研究一次，无新证据继续低频等待。",
             task["id"],stamp))
        if cur.rowcount!=1:continue
        SV.log_change(conn,"tasks",task["id"],"processing_state",
            "research_paused_no_new_evidence","research_due",
            reason="已到30天独立来源复核节点；单次重新研究，不修改禁发、收件人或发信权限",
            actor="lanjing_retained_periodic_research_worker")
        NS.upsert_notification(conn,
            dedupe_key=f"retained-research-periodic:{task['id']}:{stamp[:10]}",
            kind="retained_research_periodic_recheck",severity="info",
            title="存量客户进入低频证据复核",
            body="仅恢复自动研究一次；无新证据继续低频等待，不生成或发送邮件。",
            customer_id=task["customer_id"])
        changed.append(task["id"])
        if len(changed)>=quota:break
    if changed:conn.commit()
    return {"enabled":True,"resumed":len(changed),"daily_limit":None,"batch_limit":quota,
            "task_ids":changed,"approved":False,"sent":False}


def _recover_new_contact_evidence(conn):
    """Resume only source-changed holds; never reset retry counts on a timer."""
    rows=conn.execute(
        """SELECT t.id,t.customer_id,t.last_worker_at FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.task_type=? AND t.status='open'
             AND t.processing_state='needs_human'
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND c.status NOT IN ('暂停','停止联系','不再开发','无效联系人','终止开发','排除','禁联')
             AND (c.updated_at>t.last_worker_at
                OR EXISTS(SELECT 1 FROM contacts ct
                   WHERE ct.customer_id=t.customer_id
                     AND ct.source LIKE 'Agent官网研究:%'
                     AND ct.verified_at>t.last_worker_at
                     AND ct.verify_result='通过' AND ct.is_do_not_send=0
                     AND ct.email_mx=1))""",(CONTACT,),
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE tasks SET processing_state='research_due',
                   due_date=?,attempt_index=0,updated_at=?
               WHERE id=? AND status='open' AND processing_state='needs_human'""",
            (now_str(),now_str(),row["id"]))
    if rows:conn.commit()
    return len(rows)


def run_batch(*,limit=MAX_BATCH,searcher=None,site_research=None,
              contact_research=None,owner_user_id=None,task_types=None):
    if SCOPE.active_company()!="LANJING":
        return {"ok":True,"reason":"not_lanjing","processed":0}
    conn=get_conn()
    output=[]
    try:
        import lanjing_obsolete_identity_cleanup as OBSOLETE
        import stopped_retained_research_cleanup as STOPPED
        retired=STOPPED.retire(conn,owner_user_id=owner_user_id)
        if retired:conn.commit()
        # In multi-user mode the caller may request Alex-owned retained
        # evidence-only research. Never sweep/migrate every other employee's
        # records, infer a new sender or create outbound.
        if owner_user_id:
            obsolete={"changed":0}
            repaired={"count":0}
            resumed=0
            exhausted_research=auto_pause_exhausted_contact_research(
                conn,owner_user_id=owner_user_id,limit=60)
            resumed_paused=resume_paused_on_source_change(
                conn,owner_user_id=owner_user_id,limit=30)
            periodic_rechecks=resume_paused_on_periodic_due(
                conn,owner_user_id=owner_user_id,limit=5)
            official_mailbox_checks={"checked":0,"reason":"separate_technical_lane"}
        else:
            obsolete=OBSOLETE.apply(conn,limit=350)
            if obsolete["changed"]:
                conn.commit()
            repaired=repair_false_contact_completion(conn,apply=True)
            resumed=_recover_new_contact_evidence(conn)
            exhausted_research=auto_pause_exhausted_contact_research(
                conn,limit=60)
            resumed_paused=resume_paused_on_source_change(conn)
            periodic_rechecks=resume_paused_on_periodic_due(conn,limit=5)
            official_mailbox_checks=auto_verify_stalled_official_mailboxes(conn,limit=3)
        # No fixed daily ceiling: valid work may continue on every normal
        # orchestration cycle. Keep MAX_BATCH to bound external concurrency,
        # existing provider limits, retry backoff and customer safeguards.
        quota=max(0,min(int(limit),MAX_BATCH))
        plan_result=(plan(conn,apply=True) if quota and not owner_user_id
                     else {"created_count":0})
        chosen=TASK_SCHEDULER.choose(
            conn,now=now_str(),limit=quota,
            owner_user_id=owner_user_id,task_types=task_types)
        for task in chosen:
            cid=task["customer_id"]
            try:
                if task["task_type"]==CONTACT:
                    safe=conn.execute(
                        """SELECT 1 FROM contacts WHERE customer_id=?
                           AND verify_result='通过' AND email_mx=1
                           AND is_do_not_send=0 AND verified_at IS NOT NULL LIMIT 1""",
                        (cid,)).fetchone()
                    if task["excluded"]:
                        research={"status":"account_restricted"}
                    elif safe:
                        research={"status":"already_verified_contact",
                                  "verified_historical_contact_count":1}
                    elif (int(task.get("attempt_index") or 0)>0 or
                          '"verify_official_referral_or_buyer"' in str(
                              task.get("policy_json") or "")) and (
                            preflight:=_verify_staged_contact_for_recovery(conn,task)
                    ) is not None:
                        # Existing saved evidence receives independent MX and
                        # Luoke hard-stop preflight, not a repeated web search.
                        research=preflight
                    elif (not str(task.get("domain") or "").strip()
                          or _directory_host(str(task.get("domain") or ""))):
                        # Old rows sometimes have a directory listing as domain.
                        # Search for genuine company-origin evidence instead of
                        # repeatedly contacting the directory as an official site.
                        research=_research_public_company(
                            {**task,"domain":""},searcher=searcher,
                            site_research=site_research)
                        research["contact_status"]="official_website_not_yet_verified"
                        # A new domain is adopted only if actual first-party
                        # website BODY text independently confirms the full
                        # distinctive corporate identity. Never adopt a
                        # search-result title, directory or SEO keyword page.
                        matched=_official_homepage_from_search(
                            task,research,site_research=site_research)
                        if matched:
                            conn.execute("BEGIN IMMEDIATE")
                            fresh=conn.execute(
                                "SELECT domain,excluded,merged_into FROM customers "
                                "WHERE id=?",(cid,)).fetchone()
                            if (fresh and not fresh["excluded"]
                                    and not fresh["merged_into"] and
                                    (not fresh["domain"] or
                                     _directory_host(fresh["domain"]))):
                                previous=fresh["domain"]
                                conn.execute(
                                    "UPDATE customers SET domain=?,updated_at=? WHERE id=?",
                                    (matched["domain"],now_str(),cid))
                                import services as SV
                                SV.log_change(
                                    conn,"customers",cid,"domain",previous,
                                    matched["domain"],
                                    reason="独立官网原文验证公司身份；自动补全已有存量客户官网，不授权发信",
                                    actor="lanjing_retained_official_identity_agent")
                                conn.commit()
                                research["identity_recovered"]=matched
                                follow=(
                                    (contact_research or CR.research_customer_contacts)(
                                        conn,cid,allow_official_referral=True))
                                research["contact_research"]=follow
                                research.update({
                                    k:v for k,v in follow.items()
                                    if k in ("status","created_count",
                                      "pending_research_candidate_count",
                                      "verified_contact_count",
                                      "actionable_created_count")})
                                research["official_evidence"]=(
                                    matched["identity_evidence"]+
                                    (follow.get("official_evidence") or []))[:5]
                    else:
                        research=(contact_research or CR.research_customer_contacts)(
                            conn,cid,allow_official_referral=True)
                    # Research alone has no contact authority. Immediately
                    # verify saved first-party public mailboxes (info/sales/
                    # purchasing) via the existing real MX + history/suppression
                    # preflight. Do not strand the candidate for a full 6h
                    # website-research retry. Never fabricate an address.
                    if (research.get("pending_research_candidate_count")
                            or research.get("actionable_created_count")):
                        if conn.in_transaction:conn.commit()
                        checked=_verify_staged_contact_for_recovery(conn,task)
                        if checked is not None:
                            research["contact_preflight"]=checked
                            if checked.get("verified_contact_count"):
                                research.update({
                                    "status":checked["status"],
                                    "verified_contact_count":checked["verified_contact_count"],
                                    "verified_named_buyer_count":checked.get(
                                        "verified_named_buyer_count",0),
                                })
                else:
                    research=_research_public_company(task,searcher=searcher,site_research=site_research)
                # Keep inference separate from SQLite writes; only first-party
                # evidence is worthy of Provider/Jev semantic review.
                if research.get("official_evidence"):
                    if conn.in_transaction:conn.commit()
                    research["ai_semantic_review"]=_ai_semantic_evidence_review(
                        task,research)
                else:
                    research["ai_semantic_review"]={
                        "status":"no_official_evidence","called":False}
                # Reuse official pages already read by this Worker; never infer
                # buying a grade just because its industry/application is listed.
                product_rows=PRODUCT_EVIDENCE.evaluate(
                    conn,task,research.get("official_evidence") or [])
                product_result=PRODUCT_EVIDENCE.persist(conn,task,product_rows)
                research["retained_product_evidence"]={
                    "new":product_result["new"],
                    "updated":product_result["updated"],
                    "review_signals":product_result["review_signals"],
                    "grade_mentions":sum(x.get("product_code") is not None for x in product_rows),
                    "purchase_claim":False}
                attempt=int(task.get("attempt_index") or 0)+1
                next_action=(_contact_next_action(task,research,attempt)
                             if task["task_type"]==CONTACT else None)
                if not next_action and task["task_type"]==PRODUCT:
                    next_action=("commercial_product_evidence_review"
                                 if product_result.get("review_signals",0)>0 else
                                 "verify_actual_buyer_product_application")
                if not next_action and task["task_type"] in (COUNTRY,ENTITY):
                    next_action=("validate_official_company_identity"
                                 if research.get("official_evidence") else
                                 "await_new_first_party_identity_source")
                if next_action:
                    research["agent_next_action"]=next_action
                cooldown=(dt.timedelta(hours=6) if attempt==1 else
                          dt.timedelta(days=2) if attempt==2 else
                          dt.timedelta(days=30))
                future=(dt.datetime.now()+cooldown).strftime("%Y-%m-%d %H:%M:%S")
                status=str(research.get("status") or "needs_review")
                verified=(task["task_type"]==CONTACT and (
                          int(research.get("verified_contact_count") or 0)>0
                          or int(research.get("verified_historical_contact_count") or 0)>0))
                pending_contact=(task["task_type"]==CONTACT and not verified
                                 and int(research.get("pending_research_candidate_count")
                                         or research.get("actionable_created_count") or 0)>0)
                if pending_contact:
                    research["status"]="contact_candidate_pending_verification"
                    research["commercial_ready"]=False
                # A lexical product mention is only stored evidence, not a
                # completed commercial decision. Avoid marking the research
                # task done until the routed Provider has a grounded BUYER
                # verdict; seller/product-listing hits remain research_retry.
                commercial=research["ai_semantic_review"]
                if commercial.get("status")=="provider_quota_wait" and not verified:
                    conn.commit()
                    output.append({"task_id":task["id"],"status":"provider_quota_wait","sent":False})
                    break
                product_ready=(task["task_type"]==PRODUCT
                               and product_result["review_signals"]>0
                               and commercial.get("status")=="reviewed"
                               and commercial.get("decision")=="relevant_buyer"
                               and float(commercial.get("confidence") or 0)>=0.8
                               and bool(commercial.get("grounded_evidence_refs")))
                new_state="done" if verified or product_ready else "open"
                processing=("product_evidence_for_review" if product_ready else
                            "research_evidence_ready" if verified else
                            "research_retry")
                if (task["task_type"]==CONTACT and not verified and
                        next_action in {"pause_low_fit_review",
                           "exhausted_official_channels_review"}):
                    processing="needs_human"
                    research["hold_reason"]=next_action
                if (new_state=="open" and attempt>=3
                        and processing=="research_retry"):
                    processing="research_paused_no_new_evidence"
                    research["hold_reason"]="no_new_verifiable_source_after_three_attempts"
                # Machine-readable route is consumed by the NEXT worker pass,
                # not merely appended to a long research note (which may be
                # truncated when official pages are large).
                policy=task.get("policy_json") or "{}"
                try:policy=json.loads(policy)
                except (TypeError,ValueError):policy={}
                if not isinstance(policy,dict):policy={}
                if next_action:policy["retained_agent_next_action"]=next_action
                if processing=="needs_human":
                    import retained_human_stop_reason as STOP
                    policy["retained_human_stop"]=STOP.capture(next_action,research)
                else:
                    policy.pop("retained_human_stop",None)
                policy["retained_agent_next_action_basis"]=(
                    "anchored_provider_verdict" if research["ai_semantic_review"].get(
                        "status")=="reviewed" else "source_quality_rule")
                if processing=="research_paused_no_new_evidence":
                    policy["retained_research_source_hash"]=_source_fingerprint(
                        conn,task["customer_id"])
                    policy["retained_research_paused_reason"]=research["hold_reason"]
                conn.execute("""UPDATE tasks SET status=?,processing_state=?,is_send=0,
                  due_date=?,updated_at=?,last_worker_at=?,attempt_index=?,policy_json=?,
                  max_attempts=3,note=note||? WHERE id=?""",
                  (new_state,processing,future,now_str(),now_str(),attempt,
                   json.dumps(policy,ensure_ascii=False),
                   "\nWorker公开证据："+json.dumps(research,ensure_ascii=False,default=str)[:3500],
                   task["id"]))
                conn.commit()
                output.append({"task_id":task["id"],"kind":task["task_type"],
                               "status":status,"product_signals":product_result["review_signals"],
                               "next_action":next_action,"processing_state":processing,
                               "country_updated":False,"sent":False})
            except Exception as exc:
                conn.rollback()
                tries=int(task.get("attempt_index") or 0)+1
                wait=dt.timedelta(hours=6 if tries==1 else 48) if tries<3 else dt.timedelta(days=30)
                retry=(dt.datetime.now()+wait).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute("""UPDATE tasks SET processing_state='research_retry',
                    status='open',attempt_index=?,max_attempts=3,
                    due_date=?,last_worker_at=?,updated_at=?,
                    note=note||? WHERE id=? AND status='open'""",
                    (tries,retry,now_str(),now_str(),
                     "\\nWorker临时失败自动退避："+type(exc).__name__,task["id"]))
                conn.commit()
                output.append({"task_id":task["id"],"error":type(exc).__name__,
                               "retry_after":retry,"sent":False})
        return {"ok":True,"version":VERSION,"planned":plan_result["created_count"],
                "processed":sum(x.get("status")!="provider_quota_wait" for x in output),"results":output,
                "exhausted_internal_research_auto_paused":exhausted_research,
                "stalled_official_mailbox_checks":official_mailbox_checks,
                "resumed_on_new_evidence":resumed,
                "resumed_paused_on_new_evidence":resumed_paused,
                "periodic_research_rechecks":periodic_rechecks,
                "contact_holds":sum(x.get("processing_state")=="needs_human" for x in output),
                "false_completions_requeued":repaired["count"],
                "verified_contact_completions":sum(
                    x.get("status") in ("verified_contact_found",
                        "verified_procurement_contact",
                        "verified_company_gateway_only",
                        "already_verified_contact") for x in output),
                "pending_candidate_results":sum(
                    x.get("status") in ("contact_candidate_pending_verification",
                                       "candidate_verification_pending") for x in output),
                "supply":supply_snapshot(conn),"sent":False}
    finally:conn.close()
