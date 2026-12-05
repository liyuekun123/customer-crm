"""V3-11 event-time feedback; read only, independent mature cohorts.
The switch permits a single adjacent priority adjustment, never changes
settings, source eligibility, research budget, buyer evidence or approval.
"""
from collections import Counter,defaultdict
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
import os
import json
import acquisition_cohort_v3 as C
import prospect_source_roi as ROI
import prospect_inventory_v3 as INV
import prospect_buyer_icp_v3 as ICP

VERSION="commercial-feedback-v3"
STAGES=("promoted","sent","bounce","automatic_reply","negative_reply","human_reply","positive_reply","positive_reply_after_sent","quoted","sample_shipped","won","commercial")
MIN_CANDIDATES=20
MIN_SENT=10
MIN_POSITIVE=3
MIN_RATE_DELTA=.10
WINDOWS=3
AUTO={"自动回复","休假中","auto_reply","out_of_office","automatic_reply","autoresponder"}
NEGATIVE={"拒绝","拒绝联系","无关推销","退订","unsubscribe","rejected","negative_reply","not_interested","退信","bounce"}
POSITIVE={"询价","索样","要资料","技术交流","采购询问","报价请求","inquiry","rfq","sample_request","technical_inquiry","request_quote","request_sample"}
DISCOVERY_TYPES={"web_search_result","association_directory","exhibition_directory","public_directory","trade_directory","trade_council_directory"}
def enabled():
    return os.getenv("CRM_V311_FEEDBACK_RUNTIME")=="1" and os.getenv("CRM_V311_FEEDBACK_ACCEPTED")=="1"
def obj(x):
    try:
        v=json.loads(x or "{}")
        return v if isinstance(v,dict) else {}
    except (TypeError,ValueError):return {}
def source_profile(conn,p,t,gaps):
    # Only initial acquisition evidence tied to this run; assisted evidence
    # is displayed independently and never contributes a second primary vote.
    rows=[dict(x) for x in conn.execute("SELECT * FROM prospect_evidence WHERE candidate_id=? ORDER BY created_at,id",(p["id"],))]
    initial=[]
    for r in rows:
        if r["evidence_type"] not in DISCOVERY_TYPES or r.get("provenance") in {"prospect-multisource-v3","discovery_run_enrichment"}:continue
        at=C.stamp(r.get("created_at"))
        if not at or not t-timedelta(minutes=5)<=at<=t+timedelta(minutes=5):continue
        raw=obj(r.get("raw_text"))
        if raw.get("run_id") and raw["run_id"]!=p["discovery_run_id"]:continue
        initial.append(r)
    if not initial:gaps["missing_initial_source"]+=1
    primary=ROI._source_from_evidence(initial[0]) if initial else None
    source=primary[0] if primary else "unknown"
    # Business profile uses the actual target company's first-party pages
    # observed within its own D30 horizon. Never classify from seed/search text.
    pages=[];domain=INV.host(p.get("domain") or p.get("website"))
    for r in rows:
        at=C.stamp(r.get("created_at"));text=str(r.get("raw_text") or "").strip()
        if (domain and at and t<=at<=t+timedelta(days=30)
                and r["evidence_type"] in {"website_page","official_product","company_homepage","company_product_page"}
                and INV.host(r["source_url"])==domain and not text.startswith(("{","["))
                and r.get("provenance")!="cross_domain_identity_quarantined"):
            pages.append({"url":r["source_url"],"text":text})
    scenes={x["buyer_icp"] for x in ICP.evidence_scene(pages)}
    scene=next(iter(scenes)) if len(scenes)==1 else "mixed" if scenes else "unknown"
    assists=[]
    for r in rows:
        at=C.stamp(r.get("created_at"))
        if not at or at<t:continue
        if r["evidence_type"] not in DISCOVERY_TYPES:continue
        a=ROI._source_from_evidence(r)
        if a and a[0]!=source:assists.append((a[0],at))
    return source,scene,assists

def events(conn,p,t,deadline,gaps):
    out=defaultdict(list)
    cid=p.get("crm_customer_id")
    if not cid:return out
    c=conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    if not c or c["source_ref"]!=p["id"] or c["source_primary"]!="Prospect Discovery":
        gaps["unproven_promotion_link"]+=1;return out
    pt=C.stamp(c["created_at"])
    if not pt or pt<t:
        gaps["invalid_promotion_timestamp"]+=1;return out
    def add(k,value,earliest=None):
        at=C.stamp(value)
        if at and max(pt,earliest or pt)<=at<=deadline:out[k].append(at)
    add("promoted",pt)
    for r in conn.execute("SELECT sent_at,last_bounce_at FROM email_outbox WHERE customer_id=?",(cid,)):
        add("sent",r["sent_at"]);add("bounce",r["last_bounce_at"])
    for r in conn.execute("SELECT executed_at FROM whatsapp_outbox WHERE customer_id=? AND sent_event_id IS NOT NULL AND status='sent'",(cid,)):
        add("sent",r["executed_at"])
    for r in conn.execute("SELECT bounced_at FROM email_bounces WHERE customer_id=? AND match_status='applied'",(cid,)):
        add("bounce",r["bounced_at"])
    # Classify each canonical inbound event once. Negative/automatic takes
    # precedence over a generic reply label; do not infer positive from reply.
    for r in conn.execute("SELECT id,event_type,intent,channel,occurred_at_bj FROM events WHERE customer_id=? AND direction IN ('in','inbound')",(cid,)):
        kinds={str(r["event_type"] or "").strip().lower(),str(r["intent"] or "").strip().lower()}
        if kinds & AUTO:add("automatic_reply",r["occurred_at_bj"]);continue
        if kinds & NEGATIVE:
            if not kinds & {"退信","bounce"}:add("negative_reply",r["occurred_at_bj"])
            continue
        if not kinds & (C.REPLY_TYPES|POSITIVE):continue
        if str(r["channel"] or "").lower()=="email":
            linked=conn.execute("SELECT 1 FROM email_inbound WHERE customer_id=? AND event_id=? AND kind='reply' AND match_status='applied' AND ai_ignored_at IS NULL",(cid,r["id"])).fetchone()
            if not linked:gaps["email_reply_without_applied_lineage"]+=1;continue
        add("human_reply",r["occurred_at_bj"])
        if kinds & POSITIVE:add("positive_reply",r["occurred_at_bj"])
    # Strict opportunity provenance; draft/awaiting sample is not shipment.
    for o in conn.execute("SELECT * FROM sales_opportunities WHERE customer_id=? AND source_candidate_id=?",(cid,p["id"])):
        created=C.stamp(o["created_at"])
        if not created or created<pt or created>deadline:continue
        for r in conn.execute("SELECT created_at FROM quotes WHERE customer_id=? AND opportunity_id=?",(cid,o["id"])):add("quoted",r[0],created)
        for r in conn.execute("SELECT shipped_at FROM opportunity_samples WHERE customer_id=? AND opportunity_id=?",(cid,o["id"])):add("sample_shipped",r[0],created)
        for r in conn.execute("SELECT changed_at FROM change_log WHERE entity='sales_opportunities' AND entity_id=? AND field='stage' AND new_value='won'",(o["id"],)):add("won",r[0],created)
        if o["stage"]=="won":add("won",o["closed_at"],created)
    out["positive_reply_after_sent"]=[x for x in out["positive_reply"] if any(y<=x for y in out["sent"])]
    out["commercial"]=out["positive_reply"]+out["quoted"]+out["sample_shipped"]+out["won"]
    return out

def bucket():return Counter({"candidates":0,**dict.fromkeys(STAGES,0)})
def add(b,e):
    b["candidates"]+=1
    for k in STAGES:b[k]+=int(bool(e.get(k)))
def finish(b):
    d=dict(b);n=b["candidates"];sent=b["sent"]
    d["commercial_rate"]=round(b["commercial"]/n,4) if n else None
    d["positive_reply_per_sent"]=round(b["positive_reply_after_sent"]/sent,4) if sent else None
    return d

def report(conn,*,as_of=None):
    now=C.stamp(as_of) if as_of is not None else datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if not now:raise ValueError("invalid as_of")
    end=now.replace(hour=0,minute=0,second=0,microsecond=0)
    start=end-timedelta(days=120)
    actors=defaultdict(set)
    import database_access as DB_ACCESS
    for r,a in conn.execute(DB_ACCESS.sql_for(
        conn,
        sqlite="""SELECT json_extract(s.result_json,'$.discovery_run_id'),o.requested_by
       FROM worker_orchestrator_steps s JOIN worker_orchestrator_runs o ON o.id=s.run_id
       WHERE s.step_name='daily_acquisition' AND json_valid(s.result_json)
       AND json_extract(s.result_json,'$.discovery_run_id') IS NOT NULL""",
        pg="""SELECT substring(s.result_json FROM '"discovery_run_id"[[:space:]]*:[[:space:]]*"([^"]+)"'), o.requested_by
       FROM worker_orchestrator_steps s JOIN worker_orchestrator_runs o ON o.id=s.run_id
       WHERE s.step_name='daily_acquisition'
         AND strpos(s.result_json, '"discovery_run_id"') > 0
         AND substring(s.result_json FROM '"discovery_run_id"[[:space:]]*:[[:space:]]*"([^"]+)"') IS NOT NULL""",
    )):actors[r].add(a)
    gaps=Counter();origins=Counter();seen=set();items=[];immature=0
    # Dedup against all earlier origins, including manual imports.
    for r in conn.execute("SELECT id,domain,website FROM prospect_candidates WHERE created_at<?",(start.isoformat(sep=" "),)):
        domain=INV.host(r["domain"] or r["website"]);seen.add(("domain",domain) if domain else ("candidate",r["id"]))
    # For duplicates prefer the earliest acquisition, never whichever converts.
    for row in conn.execute("""SELECT p.*,r.created_by AS origin FROM prospect_candidates p
        LEFT JOIN discovery_runs r ON r.id=p.discovery_run_id WHERE p.created_at>=? AND p.created_at<?
        ORDER BY p.created_at,p.id""",(start.isoformat(sep=" "),end.isoformat(sep=" "))):
        p=dict(row);t=C.stamp(p["created_at"])
        if not t:continue
        origin=p.get("origin") or "unknown"
        origins[origin]+=1
        domain=INV.host(p.get("domain") or p.get("website"))
        key=("domain",domain) if domain else ("candidate",p["id"])
        if key in seen:gaps["duplicate_identity"]+=1;continue
        seen.add(key)
        if origin!="daily_acquisition" or actors.get(p["discovery_run_id"])!={"orchestrator_background"}:
            gaps["not_verified_background"]+=1;continue
        if t>=end-timedelta(days=30):
            immature+=1;continue
        source,scene,assists=source_profile(conn,p,t,gaps)
        country=p.get("country") if p.get("country_validation_status")=="confirmed" else "unknown"
        items.append((p,t,source,country or "unknown",scene,assists))
    windows=[]
    for i in range(WINDOWS):
        b=end-timedelta(days=30+i*30);a=b-timedelta(days=30)
        total=bucket();dims={x:defaultdict(bucket) for x in ("source","country","profile")};aux=defaultdict(bucket)
        for p,t,source,country,scene,assists in items:
            if not a<=t<b:continue
            e=events(conn,p,t,t+timedelta(days=30),gaps)
            add(total,e)
            for dim,val in (("source",source),("country",country),("profile",scene)):add(dims[dim][val],e)
            for sid in {sid for sid,at in assists if at<=t+timedelta(days=30)}:add(aux[sid],e)
        windows.append({"start":a.isoformat(),"end_exclusive":b.isoformat(),"horizon_days":30,"total":finish(total),
            "dimensions":{d:{k:finish(v) for k,v in sorted(m.items())} for d,m in dims.items()},
            "assisted_nonadditive":{k:finish(v) for k,v in sorted(aux.items())}})
    # D60 comparison of exactly the same latest fully D60-mature cohort.
    a=end-timedelta(days=90);b=end-timedelta(days=60);late={30:bucket(),60:bucket()}
    for p,t,*_ in items:
        if a<=t<b:
            for h in late:add(late[h],events(conn,p,t,t+timedelta(days=h),Counter()))
    rec=[]
    for dim in ("source","country","profile"):
        keys=set.intersection(*(set(w["dimensions"][dim]) for w in windows))
        for key in sorted(keys-{"unknown","mixed"}):
            evidence=[]
            for w in windows:
                m=w["dimensions"][dim][key];total=w["total"]
                unknown=Counter(w["dimensions"][dim].get("unknown",{}))+Counter(w["dimensions"][dim].get("mixed",{}))
                other_n=total["candidates"]-m["candidates"]-unknown.get("candidates",0);other_sent=total["sent"]-m["sent"]-unknown.get("sent",0)
                other_pos=total["commercial"]-m["commercial"]-unknown.get("commercial",0)
                if min(m["candidates"],other_n)<MIN_CANDIDATES or min(m["sent"],other_sent)<MIN_SENT or min(m["commercial"],other_pos)<MIN_POSITIVE:break
                delta=m["commercial"]/m["candidates"]-other_pos/other_n
                direction="increase" if delta>=MIN_RATE_DELTA else "decrease" if delta<=-MIN_RATE_DELTA else "neutral"
                evidence.append({"direction":direction,"delta":round(delta,4),"n":m["candidates"],"comparison_n":other_n})
            if len(evidence)==WINDOWS and len({e["direction"] for e in evidence})==1 and evidence[0]["direction"]!="neutral":
                rec.append({"dimension":dim,"value":key,"direction":evidence[0]["direction"],"windows":evidence,
                    "runtime_eligible":dim=="country","source_allocation_requires_existing_DS07_gate":dim=="source"})
    return {"version":VERSION,"as_of":now.isoformat(),"timezone":"Asia/Shanghai","windows":windows,
        "immature_d30_candidates":immature,"same_cohort_d30_d60":{f"D{h}":finish(v) for h,v in late.items()},"origins":dict(origins),"data_gaps":dict(gaps),
        "recommendations":rec,"status":"stable_advisory" if rec else "insufficient_or_unstable",
        "runtime_enabled":enabled(),"runtime_scope":"country_priority_only; source/profile advisory; existing DS07 remains authoritative","thresholds":{"windows":WINDOWS,"candidates_per_group":MIN_CANDIDATES,"sent_per_group":MIN_SENT,"commercial_per_group":MIN_POSITIVE,"absolute_rate_delta":MIN_RATE_DELTA},
        "primary_mutually_exclusive":True,"assisted_nonadditive":True,"assisted_note":"cohort exposure observed by horizon; not incremental lift or causal credit","no_budget_or_gate_changes":True}

def bounded_country(rows,feedback,*,priority_rank,protected=False):
    ordered=list(rows)
    if protected or not enabled() or not feedback.get("runtime_enabled"):return ordered,False
    directions={r["value"]:r["direction"] for r in feedback.get("recommendations",[]) if r["dimension"]=="country" and r.get("runtime_eligible")}
    rank={"increase":0,"decrease":2}
    for i in range(1,len(ordered)):
        a,b=ordered[i-1:i+1]
        if priority_rank(a.get("priority"))!=priority_rank(b.get("priority")):continue
        if rank.get(directions.get(a["country"]),1)>rank.get(directions.get(b["country"]),1):
            ordered[i-1],ordered[i]=b,a
            return ordered,True
    return ordered,False
