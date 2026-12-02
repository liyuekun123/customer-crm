"""Shared independent business evidence, not procurement or mailbox proof.
Only registered, enabled public source publishers and fetched scoped original
profiles are eligible. Search results are navigation hints. No new schema.
"""
from __future__ import annotations
import json,re,hashlib,datetime as dt
from html.parser import HTMLParser
from urllib.parse import urljoin,urlsplit
from collections import Counter
import shared_business_transport as T
import services as SV
from db import now_str
import prospect_website_research as WEB
import prospect_multisource_v3 as M

ACTOR="shared_business_evidence_v1"
FIELD="shared_business_evidence_result"
QUEUED="shared_business_recovery_v1"
SOURCE_TYPES={"association","exhibition","public_directory","trade","government","chamber"}
# Explicit national-government suffixes, not the country of a search result
# or a word such as "official" in its title. This adds source diversity
# without enabling a crawler registry entry or trusting arbitrary websites.
GOV_SUFFIX={
    "印度":("gov.in","nic.in"),"韩国":("go.kr",),"越南":("gov.vn",),"土耳其":("gov.tr",),
    "泰国":("go.th",),"印度尼西亚":("go.id",),"日本":("go.jp",),"美国":("gov",),
    "英国":("gov.uk",),"澳大利亚":("gov.au",),"加拿大":("gc.ca",),"巴西":("gov.br",),
    "墨西哥":("gob.mx",),"阿根廷":("gob.ar",),"智利":("gob.cl",),"哥伦比亚":("gov.co",),
    "秘鲁":("gob.pe",),"马来西亚":("gov.my",),"新加坡":("gov.sg",),"菲律宾":("gov.ph",),
    "巴基斯坦":("gov.pk",),"孟加拉":("gov.bd",),"斯里兰卡":("gov.lk",),
    "埃及":("gov.eg",),"南非":("gov.za",),"肯尼亚":("go.ke",),"阿联酋":("gov.ae",),
    "沙特阿拉伯":("gov.sa",),"中国":("gov.cn",),"法国":("gouv.fr",),"西班牙":("gob.es",),
}

# These patterns identify *explicit* operations in the original. They are
# only positive evidence fast paths, not a classification/nonbuyer rejection.
# Other languages and unclear profiles remain for source-bound AI/review.
OPERATIONS={
    "polymer_compounding":r"\b(?:manufactur(?:es|er|ers|ing)|produc(?:es|er|ers|ing)|compound(?:s|ing))\s+(?:[a-z-]+\s+){0,6}(?:masterbatch(?:es)?|polymer compounds?|plastic compounds?|engineering plastics)\b",
    "plastic_processing":r"\b(?:manufactur(?:es|er|ers|ing)|produc(?:es|er|ers|ing)|extrud(?:es|ing))\s+(?:[a-z-]+\s+){0,6}(?:plastic films?|plastic pipes?|polyethylene films?|plastic packaging|plastic products|injection.moulded products)\b",
    "rubber_processing":r"\b(?:manufactur(?:es|er|ers|ing)|produc(?:es|er|ers|ing))\s+(?:[a-z-]+\s+){0,6}(?:rubber compounds?|rubber products|rubber tyres|rubber tires|tyres|tires)\b",
    "cable_manufacturing":r"\b(?:manufactur(?:es|er|ers|ing)|produc(?:es|er|ers|ing))\s+(?:[a-z-]+\s+){0,6}(?:wire and cable|electrical cables?|cable compounds?)\b",
}
NEGATIVE=re.compile(r"\b(?:not a manufacturer|ceased operations|liquidat(?:ed|ion)|dissolved|formerly operated|no longer manufactur)\b",re.I)
MAX_PROFILES=4
MAX_SEARCHES=2

def enabled():return T.enabled()

def norm(v):return M.norm(v)
from importers.common import normalize_country,COUNTRY_MAP
def country_key(v):return norm(normalize_country(v))
def country_terms(v):
    key=country_key(v)
    if not key:return []
    return sorted({norm(v),key,*[k for k,x in COUNTRY_MAP.items() if country_key(x)==key]},key=len,reverse=True)
def country_in_text(country,text):
    return any(re.search(r"(?<!\w)"+re.escape(term)+r"(?!\w)",norm(text)) for term in country_terms(country))
def identity(v):return M.name(v)
def obj(raw):return M.obj(raw)
def publisher(url):
    # Conservative independence: related subdomains / www variants never
    # count twice. Handle common two-level suffixes; unknown suffixes remain
    # conservative (last two labels can collapse unrelated sources).
    h=T.host(url).split(".")
    return ".".join(h[-3:] if ".".join(h[-2:]) in {"co.uk","co.in","com.au","co.jp","co.kr","com.tr","org.uk","com.br","com.cn","com.tw","com.vn","co.th","com.my","org.in","gov.in","go.th","go.kr","gov.uk","gov.br","gov.au","gov.cn","gov.tr","gov.vn","go.id","gov.my","gov.sg","gov.ph","gov.pk","gov.bd","gov.lk","gov.eg","gov.za","go.ke","gov.ae","gov.sa","gouv.fr","gob.es","gob.mx","gob.ar","gob.cl","gov.co","gob.pe","nic.in","gc.ca"} else h[-2:])

class Headings(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True);self.active=None;self.values=[]
    def handle_starttag(self,tag,attrs):
        if tag in ("title","h1") and self.active is None:self.active=tag;self.parts=[]
    def handle_data(self,data):
        if self.active:self.parts.append(data)
    def handle_endtag(self,tag):
        if tag==self.active:
            self.values.append(" ".join(" ".join(self.parts).split()));self.active=None

def sources(conn,country,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if not repo._lookup("shared_source_table",*()).fetchone():return []
    return [dict(r) for r in repo._lookup("shared_source_rows",*()) if r["source_type"] in SOURCE_TYPES and country_key(r["country"])==country_key(country)]

def profile_source(url,allowed,domain,country=None):
    try:p=T.validated_url(url)
    except (ValueError,TypeError):return None
    if not p.path or p.path=="/" or publisher(url)==publisher(domain):return None
    h=T.host(url)
    for r in allowed:
        if T.host(r["entry_url"])==h:return r
    if any(h.endswith("."+suffix) for suffix in GOV_SUFFIX.get(country_key(country),())):
        return {"id":"government_origin:"+h,"source_type":"government","source_name":h,"country":country}
    # Only public COMPANY profile, never personal profiles/posts/jobs/login.
    # Self-published company description cannot count twice or establish an
    # independently verified buyer; a separate authoritative original must agree.
    if h=="linkedin.com" and re.fullmatch(r"/company/[a-zA-Z0-9_-]+(?:/about)?/?",p.path):
        return {"id":"public_company_profile:linkedin.com","source_type":"company_public_profile","source_name":"LinkedIn public company profile","country":country}
    return None

def inspect_profile(customer,url,html,source):
    """Exact company-profile scope, identity, country and linked domain.
    Reject lists, snippets, company-name-only matches and unsupported claims."""
    h=Headings();h.feed(html)
    name=identity(customer.get("name"))
    if not name or len(name)<5 or not any(identity(x)==name for x in h.values):
        return None
    text,links=WEB._parse_html(html)
    text=" ".join(text.split())
    if not text or len(text)>100000 or NEGATIVE.search(text):return None
    if norm(customer.get("name")) not in norm(text):return None
    country=customer.get("country")
    if not country_in_text(country,text):return None
    domain=T.host(customer.get("domain") or "")
    linked={T.host(urljoin(url,x[0])) for x in links if x and str(x[0]).startswith("https://")}
    if not domain:
        # A company-labelled website link may establish a domain candidate,
        # never a guessed company domain from name or email.
        from prospect_source_identity_resolver import _candidate_url_ok
        explicit=set()
        for href,label in links:
            if not str(href).startswith("https://"):continue
            target=T.host(href)
            if not target or publisher(href)==publisher(url) or not _candidate_url_ok(href,url,""):continue
            if norm(label) in {"website","web site","company website","official website","visit website","site web","webseite","sitio web","sito web"} or T.host(str(label or ""))==target:
                explicit.add(target)
        if len(explicit)!=1:return None
        domain=next(iter(explicit))
    if domain not in linked:return None
    matches=[]
    for category,pattern in OPERATIONS.items():
        match=re.search(pattern,text,re.I)
        if match:matches.append({"category":category,"excerpt":match.group()[:240]})
    return {"source_id":source["id"],"source_type":source["source_type"],"source_name":source["source_name"],
            "source_url":url,"publisher":publisher(url),"company_name":customer["name"],"domain":domain,"country":customer["country"],
            "heading":next(x for x in h.values if identity(x)==name),"domain_link":domain,
            "original_text":text[:10000],"content_sha256":hashlib.sha256(html.encode()).hexdigest(),
            "operations":matches,"observed_at":now_str(),"verification":"fetched_original_scoped_profile",
            "purchase_proven":False,"contact_proven":False}

def assess(conn,customer,rows,*,repository=None):
    """Revalidate stored evidence on read, including active trust registry and
    exact current identity. Conflicting category/identity never auto-promotes."""
    allowed=sources(conn,customer.get("country"),repository=repository)
    accepted=[];cats={}
    for x in rows:
        if not isinstance(x,dict) or x.get("verification")!="fetched_original_scoped_profile":continue
        url=x.get("source_url") or "";source=profile_source(url,allowed,customer.get("domain") or "",customer.get("country"))
        if not source or x.get("source_id")!=source["id"] or x.get("publisher")!=publisher(url):continue
        if identity(x.get("company_name"))!=identity(customer.get("name")) or identity(x.get("heading"))!=identity(customer.get("name")):continue
        target=T.host(customer.get("domain") or "")
        if country_key(x.get("country"))!=country_key(customer.get("country")) or not x.get("domain") or x.get("domain_link")!=x.get("domain") or (target and x.get("domain")!=target):continue
        text=str(x.get("original_text") or "")
        if not text or NEGATIVE.search(text) or norm(customer.get("name")) not in norm(text):continue
        if not country_in_text(customer.get("country"),text):continue
        if not re.fullmatch(r"[0-9a-f]{64}",str(x.get("content_sha256") or "")):continue
        try:
            age=dt.datetime.fromisoformat(now_str())-dt.datetime.fromisoformat(x["observed_at"])
            if age.days>180 or age.total_seconds()<-300:continue
        except (ValueError,TypeError,KeyError):continue
        accepted.append(x)
        for operation in x.get("operations") or []:
            if not isinstance(operation,dict):continue
            category=operation.get("category");excerpt=str(operation.get("excerpt") or "")
            if category in OPERATIONS and excerpt and excerpt in text and re.fullmatch(OPERATIONS[category],excerpt,re.I):
                cats.setdefault((x["domain"],category),{}).setdefault(x["publisher"],hashlib.sha256(norm(text).encode()).hexdigest())
    confirmed=[(domain,category) for (domain,category),v in cats.items() if len(v)>=2 and len(set(v.values()))>=2]
    domains={x[0] for x in confirmed}
    corroborated=sorted({x[1] for x in confirmed}) if len(domains)==1 else []
    target=T.host(customer.get("domain") or "")
    candidate_domain=next(iter(domains)) if len(domains)==1 else None
    # Do not grant readiness while multiple identities compete, or until
    # the independently corroborated domain is bound to the CRM record.
    return {"ready":bool(corroborated and target and target==candidate_domain),"domain_candidate":candidate_domain,"categories":corroborated,
            "sources":accepted[:MAX_PROFILES],"publisher_count":len({x["publisher"] for x in accepted}),
            "reason":"independent_business_category_corroborated" if corroborated and target else "independent_domain_candidate" if candidate_domain else "independent_evidence_incomplete",
            "purchase_proven":False,"contact_proven":False}

def stored(conn,customer,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if not enabled() or not customer.get("country"):
        return {"ready":False,"sources":[],"categories":[],"reason":"independent_evidence_not_available"}
    row=repo._lookup("shared_stored",*(customer["id"],ACTOR,FIELD)).fetchone()
    if not row:return {"ready":False,"sources":[],"categories":[],"reason":"independent_evidence_not_available"}
    return assess(conn,customer,obj(row[0]).get("sources") or [],repository=repo)

def original_search_queries(customer,allowed):
    name=str(customer["name"])[:160].replace('"',"")
    country=str(allowed[0]["country"] if allowed else next((x for x in country_terms(customer["country"]) if x.isascii()),customer["country"]))[:80].replace('"',"")
    return [f'"{name}" "{country}" member exhibitor company profile',f'"{name}" "{T.host(customer.get("domain") or "") or country}" manufacturer']


def collect(conn,customer,*,searcher=None,fetcher=None,extra_urls=(),repository=None):
    """Bounded public source discovery. Existing registered trust is required;
    unknown search hosts remain hints, never promoted by the search result."""
    if repository is not None and (repository.conn is not conn or searcher is None or fetcher is None):raise ValueError('Explicit isolated shared research transport required')
    allowed=sources(conn,customer.get("country"),repository=repository)
    if not customer.get("country"):
        return {"ready":False,"sources":[],"categories":[],"reason":"no_registered_source_or_identity","search_calls":0,"fetch_calls":0}
    from prospect_web_search import search
    if searcher is None:
        def searcher(q,limit=8):
            cname=identity(customer.get("name"))
            def match(hit):
                h=T.host(hit.get("url") or "")
                target=T.host(customer.get("domain") or "")
                label=identity(str(hit.get("title") or "")+" "+str(hit.get("description") or ""))
                return bool((target and h==target) or (cname and len(cname)>=5 and cname in label))
            return search(q,limit,relevance=match)
    fetcher=fetcher or T.fetch
    saved=stored(conn,customer,repository=repository)
    if saved["ready"]:
        return {**saved,"search_calls":0,"fetch_calls":0,"attempts":[],"reused_source_count":len(saved["sources"]),"new_source_count":0}
    urls=list(dict.fromkeys(extra_urls))
    calls=0
    for q in original_search_queries(customer,allowed):
        calls+=1
        try:urls += [x.get("url") for x in searcher(q,limit=8) if isinstance(x,dict) and isinstance(x.get("url"),str)]
        except Exception:continue
    previous=saved.get("sources",[])
    rows=list(previous);attempts=[];unreviewed=[]
    candidates=[]
    for url in list(dict.fromkeys(urls)):
        if not isinstance(url,str) or url in {x["source_url"] for x in rows}:continue
        try:p=T.validated_url(url)
        except (ValueError,TypeError):continue
        if publisher(url)==publisher(customer.get("domain") or "") or p.path in ("","/"):continue
        source=profile_source(url,allowed,customer.get("domain") or "",customer.get("country"))
        if source:candidates.append((0,url,source))
        else:
            # Unknown publishers may be searched and read as scoped originals,
            # but never treated as verified company facts. Exclude utilities,
            # personal/social pages and generic search services.
            # Domain-candidate policy rejects directories; that is correct
            # when guessing a COMPANY website, but directory profiles can be
            # valid source-review candidates. Never allow these to satisfy
            # independent-source readiness until publisher trust is verified.
            host=T.host(url)
            bad={"google.com","bing.com","duckduckgo.com","wikipedia.org","facebook.com","instagram.com","youtube.com","x.com","twitter.com","linkedin.com"}
            if not any(host==h or host.endswith("."+h) for h in bad) and not re.search(r"/(?:search|login|signin|jobs)(?:/|$)",p.path,re.I):
                candidates.append((1,url,{"id":"unreviewed:"+host,"source_type":"publisher_review_required","source_name":host}))
    for rank,url,source in sorted(candidates,key=lambda x:x[0]):
        if len(attempts)>=MAX_PROFILES:break
        if rank and sum(x.get("publisher_review_required",False) for x in attempts)>=2:continue
        try:
            original=fetcher(url)
            proof=inspect_profile(customer,url,original,source)
            headings=Headings();headings.feed(original)
            text,_=WEB._parse_html(original)
            reason=("matched" if proof else "company_heading_unconfirmed" if not any(identity(x)==identity(customer.get("name")) for x in headings.values)
                    else "country_unconfirmed" if not country_in_text(customer.get("country"),text) else "identity_domain_or_profile_scope_unconfirmed")
            attempts.append({"url":url,"status":"original_profile_matched" if proof else "original_profile_not_sufficient","reason":reason,"publisher_review_required":bool(rank)})
            if proof and not rank:rows.append(proof)
            elif proof:
                unreviewed.append({"source_url":url,"source_name":source["source_name"],"company_name":proof["company_name"],"domain":proof["domain"],"country":proof["country"],"heading":proof["heading"],"original_text":proof["original_text"][:3000],"content_sha256":proof["content_sha256"],"operations":proof["operations"],"observed_at":proof["observed_at"],"verification":"publisher_review_required"})
        except Exception as exc:
            attempts.append({"url":url,"status":"fetch_failed","reason":T.error_class(exc),"publisher_review_required":bool(rank)})
        if (a:=assess(conn,customer,rows,repository=repository))["ready"] or a.get("domain_candidate"):break
    result=assess(conn,customer,rows,repository=repository)
    result["publisher_review_candidates"]=unreviewed
    if not result["ready"] and unreviewed:result["reason"]="publisher_review_required"
    reused=len({x["source_url"] for x in previous}&{x["source_url"] for x in result["sources"]})
    result.update(search_calls=calls,fetch_calls=len(attempts),attempts=attempts,
                  reused_source_count=reused,new_source_count=len(result["sources"])-reused)
    return result

def adopt_domain(conn,customer,result,*,repository=None):
    """Only a normal Intake worker, with two original corroborating profiles.
    Existing company/domain collisions remain a human identity question.
    No first-party claim, no country/timezone invention."""
    import customer_intake as I
    checked=assess(conn,customer,result.get("sources",[]),repository=repository)
    domain=checked.get("domain_candidate")
    if customer.get("domain") or not domain or not checked.get("categories"):return False
    if (repository.shared_collision(customer["id"],domain) if repository else conn.execute("SELECT 1 FROM customers WHERE id<>? AND COALESCE(merged_into,'')='' AND (lower(trim(domain))=? OR (COALESCE(norm_name,'')<>'' AND norm_name=(SELECT norm_name FROM customers WHERE id=?))) LIMIT 1",(customer["id"],domain,customer["id"])).fetchone()):return False
    changed=repository.adopt_shared_domain(customer,domain,now_str()) if repository else conn.execute("""UPDATE customers SET domain=?,updated_at=? WHERE id=? AND trim(COALESCE(domain,''))=''
        AND country=? AND name=? AND source_primary='Customer Intake' AND excluded=1 AND status='待背调'
        AND exclude_reason=? AND COALESCE(merged_into,'')=''""",(domain,now_str(),customer["id"],customer["country"],customer["name"],I.HOLD)).rowcount
    if changed:SV.log_change(conn,"customers",customer["id"],"domain",None,domain,reason="two independent fetched company profiles corroborate exact domain; not first-party verification",actor=ACTOR,evidence={"sources":[x["source_url"] for x in checked["sources"]],"domain_evidence_kind":"independent_original_profiles"},write_row=repository.audit_row if repository else None)
    return bool(changed)

def record(conn,customer,result,*,repository=None):
    # Source payload remains separate from official pages. No fake website
    # proof, no contact persistence, no approval changes.
    stamp=now_str()
    proof={"sources":result.get("sources",[])[:MAX_PROFILES],"categories":result.get("categories",[]),
           "search_calls":result.get("search_calls",0),"fetch_calls":result.get("fetch_calls",0),
           "attempts":result.get("attempts",[])[:MAX_PROFILES],"ready":bool(result.get("ready")),"reason":result.get("reason"),
           "reused_source_count":int(result.get("reused_source_count") or 0),"new_source_count":int(result.get("new_source_count") or 0),
           "publisher_review_candidates":result.get("publisher_review_candidates",[])[:2]}
    SV.log_change(conn,"customers",customer["id"],FIELD,None,stamp+":"+str(result.get("reason")),reason="fetched public independent originals; not purchase/mailbox proof",actor=ACTOR,evidence=proof,write_row=repository.audit_row if repository else None)

def queue_intake(conn,*,limit=3,now=None,repository=None):
    """At most three terminal gaps per normal Intake cycle. Audit one attempt
    per version/job. No reset of prior attempts or silent replacement of proof.
    Existing ready jobs and country/category-only recovery keep their lanes."""
    if repository is not None and repository.conn is not conn:raise ValueError('Intake shared queue connection mismatch')
    if not enabled():return []
    import customer_intake as I
    now=now or now_str()
    waiting=repository.shared_waiting(QUEUED) if repository else conn.execute("SELECT count(*) FROM crm_intake_research_jobs WHERE status IN ('retry','running') AND last_error=?",(QUEUED,)).fetchone()[0]
    limit=min(limit,max(0,6-waiting))
    if not limit:return []
    rows=repository.shared_queue_rows(I.HOLD,ACTOR,limit*8) if repository else conn.execute("""SELECT r.id,r.customer_id,r.last_error,r.status,c.domain,c.country
        FROM crm_intake_research_jobs r JOIN customers c ON c.id=r.customer_id
        JOIN crm_intake_trial_jobs j ON j.customer_id=c.id
        WHERE c.source_primary='Customer Intake' AND c.excluded=1 AND c.status='待背调'
          AND c.exclude_reason=? AND COALESCE(c.merged_into,'')='' AND j.outbox_id IS NULL
          AND j.stage='category_evidence_waiting' AND trim(COALESCE(c.country,''))<>''
          AND r.status IN ('needs_human','auto_deferred','evidence_exhausted')
          AND NOT EXISTS(SELECT 1 FROM change_log l WHERE l.entity='crm_intake_research_jobs'
              AND l.entity_id=r.id AND l.field='shared_business_recovery_queued' AND l.actor=?)
        ORDER BY CASE WHEN lower(COALESCE(r.last_error,'')) LIKE '%ssl%' OR lower(COALESCE(r.last_error,'')) LIKE '%tls%' OR lower(COALESCE(r.last_error,'')) LIKE '%certificate%' THEN 0 ELSE 1 END,r.updated_at,r.id LIMIT ?""",(I.HOLD,ACTOR,limit*8)).fetchall()
    queued=[]
    from lanjing_intake_dependency_recovery import _soft_customer
    for r in rows:
        if len(queued)>=limit:break
        if not r["country"] or not _soft_customer(conn,r["customer_id"],repository=repository):continue
        n=repository.shared_queue_row(r,now,QUEUED) if repository else conn.execute("""UPDATE crm_intake_research_jobs SET status='retry',due_at=?,last_error=?,updated_at=?
            WHERE id=? AND status=?""",(now,QUEUED,now,r["id"],r["status"])).rowcount
        if n:
            SV.log_change(conn,"crm_intake_research_jobs",r["id"],"shared_business_recovery_queued",r["status"],QUEUED,
                reason="one bounded shared transport / independent originals pass",actor=ACTOR,evidence={"prior_error":str(r["last_error"] or "")[:450],"customer_id":r["customer_id"]},write_row=repository.recovery_audit if repository else None)
            queued.append(r["customer_id"])
    return queued

def context(conn,customer,*,repository=None):
    p=stored(conn,customer,repository=repository)
    return {"ready":p["ready"],"categories":p.get("categories",[]),
      "sources":[{"source_url":x["source_url"],"source_type":x["source_type"],
          "operations":x.get("operations",[]),"scope":"independent_company_business_profile_not_purchase_or_contact_proof"}
          for x in p.get("sources",[])],
      "website_verified":False,"purchase_proven":False,"contact_proven":False}

def finish(conn,job,customer,*,ready,reason,official=False,repository=None):
    SV.log_change(conn,"crm_intake_research_jobs",job["id"],"shared_business_recovery_finished",None,now_str()+":"+reason,
        reason=reason,actor=ACTOR,evidence={"customer_id":customer["id"],"ready":bool(ready),"official":bool(official)},write_row=repository.audit_row if repository else None)
    if repository:repository.wake_trial(customer["id"],now_str())
    else:conn.execute("UPDATE crm_intake_trial_jobs SET next_attempt_at=? WHERE customer_id=? AND stage='category_evidence_waiting'",(now_str(),customer["id"]))

def metrics(conn):
    rows=conn.execute("""SELECT entity_id,evidence_json FROM change_log WHERE entity='customers' AND actor=? AND field=?
        ORDER BY id DESC""",(ACTOR,FIELD)).fetchall()
    latest={}
    for r in rows:latest.setdefault(r["entity_id"],obj(r["evidence_json"]))
    queue=conn.execute("SELECT count(DISTINCT entity_id) FROM change_log WHERE actor=? AND field='shared_business_recovery_queued'",(ACTOR,)).fetchone()[0]
    finished={}
    for r in conn.execute("""SELECT entity_id,evidence_json,changed_at FROM change_log WHERE actor=? AND field='shared_business_recovery_finished' ORDER BY id DESC""",(ACTOR,)):
        finished.setdefault(r["entity_id"],(obj(r["evidence_json"]),r["changed_at"]))
    ready={x.get("customer_id"):stamp for x,stamp in finished.values() if x.get("ready") and x.get("customer_id")}
    mail=sum(bool(conn.execute("""SELECT 1 FROM email_outbox WHERE customer_id=? AND created_at>=? AND status NOT IN ('cancelled','canceled','deleted') LIMIT 1""",(cid,stamp)).fetchone()) for cid,stamp in ready.items())
    reused=sum(int(x.get("reused_source_count") or 0) for x in latest.values())
    new=sum(int(x.get("new_source_count") or 0) for x in latest.values())
    def ratio(n,d):return {"numerator":n,"denominator":d,"rate":n/d if d else None}
    return {"queued":queue,"finished":len(finished),"business_ready":len(ready),"independent_attempted_customers":len(latest),
        "independent_corroborated":sum(bool(x.get("ready")) for x in latest.values()),
        "source_fetches":sum(int(x.get("fetch_calls") or 0) for x in latest.values()),
        "publisher_review_customers":sum(bool(x.get("publisher_review_candidates")) for x in latest.values()),
        "rates":{"research_success":ratio(len(ready),len(finished)),"independent_source_reuse":ratio(reused,reused+new),
                 "draft_after_recovery":ratio(mail,len(ready))},
        "scope":"shared recovery cohort; post-recovery drafts are temporal association, not proven causal or replies"}
