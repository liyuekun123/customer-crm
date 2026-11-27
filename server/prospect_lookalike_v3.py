"""V3-10 anonymous, source-bound profiles and bounded manual exploration.
All planning is read-only. Only the existing Discovery worker executes a
separately authorized pilot. No seed names, URLs, contacts or transaction
facts are sent to search; no score or qualification bonus is granted.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import re
from collections import defaultdict,Counter
from db import now_str
import prospect_buyer_icp_v3 as ICP
import prospect_product_readiness_v3 as PRODUCT
import prospect_multisource_v3 as MS
import prospect_discovery_service as DISC
import prospect_discovery_settings as SETTINGS
import qg06_novelty_conversion as NOVELTY

VERSION="lookalike-v3"
ORIGIN="lookalike_pilot"
MAX_QUERIES=2
MAX_CANDIDATES=5
MAX_RESEARCH_PER_QUERY=2
WINDOW_DAYS=7
MIN_AB=10
MIN_PURCHASE=3
MIN_REPLIES=3
MIN_TIMING=5
POSITIVE={"询价","索样","要资料","技术交流","采购询问","报价请求","inquiry","rfq","sample_request","technical_inquiry","request_quote","request_sample"}
NON_REPLY={"自动回复","休假中","无关推销","退信","拒绝","拒绝联系","unsubscribe","auto_reply","out_of_office","bounce","rejected"}
REGIONS={
 "South Asia":{"India","Pakistan","Bangladesh","Sri Lanka"},
 "Southeast Asia":{"Vietnam","Thailand","Indonesia","Malaysia","Philippines","Singapore","Cambodia"},
 "East Asia":{"South Korea","Japan","Taiwan"},
 "Middle East and North Africa":{"UAE","Saudi Arabia","Egypt","Oman","Qatar","Kuwait","Jordan","Morocco","Tunisia","Algeria"},
 "Europe":{"Italy","Netherlands","France","Germany","Belgium","Spain","Portugal","Poland","Czech Republic","Romania","Turkey","United Kingdom","Latvia"},
 "Latin America":{"Brazil","Argentina","Mexico","Chile","Colombia","Peru"},
 "East Africa":{"Kenya","Tanzania","Uganda"},
}
def region(country):
    return next((k for k,v in REGIONS.items() if country in v),country)
def hash_id(*x):
    return hashlib.sha256(json.dumps(x,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:24]
def stamp(v):
    try:return dt.datetime.fromisoformat(str(v)[:19])
    except (ValueError,TypeError):return None
def evidence_size(pages):
    # Explicit headcount only. Not guessed from revenue, website or region.
    found=[]
    for page in pages:
        for m in re.finditer(r"\b(?:we employ|our workforce of|we have)\s+([\d,]+)\s+(?:employees|staff members)\b",page["text"],re.I):
            digits=m.group(1).replace(",","")
            if not digits.isdigit():continue
            n=int(digits)
            if n>0:found.append(("small" if n<50 else "medium" if n<250 else "large",page["id"]))
    sizes={x[0] for x in found}
    return (next(iter(sizes)),sorted({x[1] for x in found})) if len(sizes)==1 else ("unknown",[])
def commercial(conn,p,*,as_of):
    cid=p.get("crm_customer_id")
    if not cid:return []
    c=conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    if not c or c["excluded"] or c["merged_into"] or c["source_primary"]!="Prospect Discovery" or c["source_ref"]!=p["id"]:return []
    if PRODUCT.host(c["domain"])!=PRODUCT.host(p.get("domain")):return []
    promotion=conn.execute("""SELECT changed_at FROM change_log WHERE entity='prospect_candidates' AND entity_id=?
        AND field='crm_customer_id' AND new_value=? ORDER BY changed_at LIMIT 1""",(p["id"],cid)).fetchone()
    cutoff=stamp(promotion["changed_at"]) if promotion else None
    if not cutoff or cutoff>as_of:return []
    refs=[]
    for r in conn.execute("""SELECT id,event_type,intent,occurred_at_bj FROM events WHERE customer_id=?
        AND direction IN ('in','inbound') ORDER BY occurred_at_bj,id""",(cid,)):
        t=stamp(r["occurred_at_bj"])
        if not t or t>as_of or (cutoff and t<cutoff):continue
        kinds={str(r["event_type"] or "").strip(),str(r["intent"] or "").strip()}
        if kinds & NON_REPLY or not kinds & POSITIVE:continue
        refs.append({"kind":"inquiry","ref":r["id"]})
        # Applied inbound, linked to the positive interaction. A generic or
        # negative reply is not a positive business seed.
        for e in conn.execute("SELECT id,received_at_bj FROM email_inbound WHERE customer_id=? AND event_id=? AND kind='reply' AND match_status='applied' AND ai_ignored_at IS NULL",(cid,r["id"])):
            when=stamp(e["received_at_bj"])
            if when and when<=as_of and (not cutoff or when>=cutoff):
                refs.append({"kind":"real_reply","ref":e["id"]})
    return refs
def build(conn,*,as_of=None):
    now=as_of or stamp(now_str())
    exclusions=Counter();seeds=[];ab=set();purchases=set();replies=set();timing=set()
    seen_domains=set()
    rows=conn.execute("""SELECT pc.*,q.grade AS v3_grade,q.total_score AS v3_score,dr.created_by AS origin
       FROM prospect_candidates pc JOIN prospect_quality_scores q ON q.candidate_id=pc.id
       LEFT JOIN discovery_runs dr ON dr.id=pc.discovery_run_id
       WHERE q.grade IN ('A','B') ORDER BY CASE WHEN pc.crm_customer_id IS NOT NULL THEN 0 ELSE 1 END,q.total_score DESC,pc.id""").fetchall()
    for row in rows:
        p=dict(row);domain=PRODUCT.host(p.get("domain") or p.get("website"))
        if not domain or p["discovery_status"]=="rejected" or p.get("origin") in {"ds04_pilot",ORIGIN} or p.get("buyer_fit") not in {"target_buyer","distributor_buyer"} or p.get("country_validation_status")!="confirmed" or not p.get("country"):
            exclusions["not_verified_buyer_identity"]+=1;continue
        if DISC.company_identity_quality(p["company_name"],domain).get("suspicious"):
            exclusions["suspicious_identity"]+=1;continue
        if p.get("crm_customer_id"):
            c=conn.execute("SELECT excluded,merged_into FROM customers WHERE id=?",(p["crm_customer_id"],)).fetchone()
            if not c or c["excluded"] or c["merged_into"]:
                exclusions["excluded_or_merged"]+=1;continue
        pages=[x for x in PRODUCT.original_pages(conn,p) if stamp(x.get("created_at")) and stamp(x["created_at"])<=now]
        verdict=PRODUCT.semantic_verdict(conn,p,pages)
        if not pages or (verdict and verdict["decision"]=="nonbuyer"):
            exclusions["no_independent_official_evidence"]+=1;continue
        if domain in seen_domains:
            exclusions["duplicate_domain"]+=1;continue
        seen_domains.add(domain);ab.add(domain)
        refs=commercial(conn,p,as_of=now)
        for ev in conn.execute("SELECT * FROM prospect_evidence WHERE candidate_id=? AND evidence_type IN ('importyeti_trade','manual_trade_public')",(p["id"],)):
            ev=dict(ev)
            if not stamp(ev.get("created_at")) or stamp(ev["created_at"])>now:continue
            v=MS.validated_trade(conn,p,ev,today=now.date())
            if v["purchase_evidence_eligible"]:
                age=(now.date()-dt.date.fromisoformat(v["shipment_date"])).days
                if age<=1095:
                    purchases.add(domain);refs.append({"kind":"historical_purchase","ref":ev["id"]})
                    if age<=365:timing.add(domain)
        if any(r["kind"]=="real_reply" for r in refs):replies.add(domain)
        if not refs:
            exclusions["no_positive_commercial_evidence"]+=1;continue
        scenes=ICP.evidence_scene([{"url":x["source_url"],"text":x["text"]} for x in pages])
        # Distribution must be corroborated by an original page, not buyer_fit alone.
        if p["buyer_fit"]=="distributor_buyer":
            for x in pages:
                if re.search(r"\b(?:we distribute|distributor of|we supply)\s+(?:specialty\s+)?(?:polymer additives|plastic additives|rubber additives)\b",x["text"],re.I):
                    scenes.append({"buyer_icp":"distributor","source_url":x["source_url"]});break
        if not scenes:
            exclusions["no_source_bound_scene"]+=1;continue
        size,size_refs=evidence_size(pages)
        for scene in sorted({x["buyer_icp"] for x in scenes}):
            evidence_ids=sorted({x["id"] for x in pages if any(s["buyer_icp"]==scene and s["source_url"]==x["source_url"] for s in scenes)})
            seeds.append({"seed_id":hash_id("seed",p["id"]),"candidate_id":p["id"],"scene":scene,
                "country":p["country"],"region":region(p["country"]),"size":size,
                "evidence_ids":evidence_ids,"size_evidence_ids":size_refs,
                "commercial_refs":refs,"grade":p["v3_grade"]})
    grouped=defaultdict(list)
    for s in seeds:grouped[(s["scene"],s["region"],s["size"])].append(s)
    profiles=[]
    for (scene,reg,size),items in sorted(grouped.items()):
        lineage=sorted(items,key=lambda x:x["seed_id"])
        profiles.append({"profile_id":hash_id(VERSION,scene,reg,size),"scene":scene,"region":reg,"size":size,
            "countries":sorted({x["country"] for x in items}),"seed_count":len({x["seed_id"] for x in items}),
            "lineage":lineage,"retrieval_only":True,"score_bonus":0,"purchase_proof":False})
    gate={"v3_ab":{"actual":len(ab),"required":MIN_AB},"strong_purchase":{"actual":len(purchases),"required":MIN_PURCHASE},"real_replies":{"actual":len(replies),"required":MIN_REPLIES}}
    ready=all(x["actual"]>=x["required"] for x in gate.values()) and bool(profiles)
    return {"version":VERSION,"ready":ready,"status":"ready" if ready else "locked_until_mature",
        "threshold":gate,"timing_count":len(timing),"profiles":profiles,"seed_count":len({x["seed_id"] for x in seeds}),
        "exclusions":dict(exclusions),"expansion_enabled":False,"requires_manual_start":True,
        "limits":{"queries":MAX_QUERIES,"candidates":MAX_CANDIDATES,"website_research_per_query":MAX_RESEARCH_PER_QUERY,"window_days":WINDOW_DAYS},
        "no_seed_facts_in_query":True,"score_bonus":0}

def budget(conn,*,as_of=None,exclude_run=None):
    now=as_of or stamp(now_str())
    since=(now-dt.timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    rows=conn.execute("SELECT id,status,started_at FROM discovery_runs WHERE created_by=? AND (started_at>=? OR status IN ('pending','running'))",(ORIGIN,since)).fetchall()
    used=[dict(r) for r in rows if r["id"]!=exclude_run]
    return {"available":not used,"reserved_runs":len(used),"window_days":WINDOW_DAYS}

def plan(conn,profile_id,country,*,as_of=None,exclude_run=None,report=None):
    report=report or build(conn,as_of=as_of)
    profile=next((x for x in report["profiles"] if x["profile_id"]==profile_id),None)
    settings=SETTINGS.country_setting(conn,country)
    reasons=[]
    if not report["ready"]:reasons.append("maturity_gate_locked")
    if not profile:reasons.append("profile_missing")
    if not settings or not settings["is_enabled"]:reasons.append("country_not_enabled")
    if profile and region(country)!=profile["region"]:reasons.append("outside_profile_region")
    b=budget(conn,as_of=as_of,exclude_run=exclude_run)
    if not b["available"]:reasons.append("weekly_pilot_budget_reserved")
    queries=[];codes=[]
    if profile and settings and settings["is_enabled"] and region(country)==profile["region"]:
        scene=profile["scene"];catalog=ICP.compatible(ICP.active_catalog(conn),scene)
        if catalog:
            codes=[catalog[0]["product_code"]]
            i=next(i for i,s in enumerate(ICP.SCENES) if s[0]==scene)
            lang,label=ICP.MARKETS.get(country,("en",country))
            variants=[("en",ICP.SCENES[i][1]+" "+country)]
            if lang!="en":variants.insert(0,(lang,ICP.LOCALES[lang][i]+" "+label))
            if profile["size"] in {"small","medium","large"}:
                size_query=ICP.SCENES[i][1]+" "+country+" "+profile["size"]+" sized company"
                if lang!="en":variants[1]=("en",size_query)
                else:variants.append(("en",size_query))
            history=NOVELTY.recent_executed(conn,country=country,product_codes=codes,as_of=as_of)["queries"]
            for language,q in variants:
                if NOVELTY._normalized(q) in history:continue
                queries.append({"query":q,"query_type":"application" if scene!="distributor" else "buyer_type",
                    "country":country,"product_code":codes[0],"category":catalog[0]["category"],
                    "buyer_icp":scene,"language":language,"intent_version":ICP.VERSION,
                    "retrieval_only":True,"lookalike_profile_id":profile_id})
        if not queries:reasons.append("no_novel_compatible_query")
    return {"version":VERSION,"eligible":not reasons and bool(queries),"blocked_by":reasons,"profile_id":profile_id,
        "country":country,"queries":queries[:MAX_QUERIES],"product_codes":codes,"candidate_cap":MAX_CANDIDATES,
        "budget":b,"lineage":profile["lineage"] if profile else [],"profile_size":profile["size"] if profile else "unknown","size_is_advisory":True,"score_bonus":0,"retrieval_only":True}
