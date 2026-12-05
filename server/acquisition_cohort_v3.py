"""Read-only V3 event-time cohort metrics. No operational decisions."""
from datetime import datetime, timedelta
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo
import prospect_source_roi as ROI

TZ = ZoneInfo("Asia/Shanghai")
STAGES = ("promoted", "drafted", "approved", "sent", "bounced", "replied")
REPLY_TYPES = {"客户回复","reply","inbound_reply","email_reply","whatsapp_reply","询价","索样","要资料","技术交流","转介","拒绝"}
NON_REPLY = {"自动回复","休假中","无关推销","退信"}

def stamp(value):
    try:
        t = datetime.fromisoformat(str(value))
        return t.astimezone(TZ).replace(tzinfo=None) if t.tzinfo else t
    except (ValueError, TypeError):
        return None

def _metric(n, d):
    return {"numerator": n, "denominator": d, "rate": round(n/d, 4) if d else None}

def report(conn, *, start, end, as_of, horizons=(7,30,60)):
    start, end, as_of = map(stamp, (start,end,as_of))
    if not start or not end or not as_of or start >= end or end > as_of:
        raise ValueError("require start < end <= as_of")
    origins = Counter()
    triggers = Counter()
    run_actors = defaultdict(set)
    import database_access as DB_ACCESS
    for rid, actor in conn.execute(DB_ACCESS.sql_for(
        conn,
        sqlite="""
        SELECT json_extract(s.result_json,'$.discovery_run_id'),o.requested_by
        FROM worker_orchestrator_steps s JOIN worker_orchestrator_runs o ON o.id=s.run_id
        WHERE s.step_name='daily_acquisition' AND json_valid(s.result_json)
        AND json_extract(s.result_json,'$.discovery_run_id') IS NOT NULL
        """,
        pg="""
        SELECT substring(s.result_json FROM '"discovery_run_id"[[:space:]]*:[[:space:]]*"([^"]+)"'), o.requested_by
        FROM worker_orchestrator_steps s JOIN worker_orchestrator_runs o ON o.id=s.run_id
        WHERE s.step_name='daily_acquisition'
          AND strpos(s.result_json, '"discovery_run_id"') > 0
          AND substring(s.result_json FROM '"discovery_run_id"[[:space:]]*:[[:space:]]*"([^"]+)"') IS NOT NULL
        """,
    )):
        run_actors[rid].add(actor or "unknown")
    gaps = Counter()
    items = []
    linked = set()
    rows = conn.execute("""SELECT p.id,p.created_at,p.crm_customer_id,
        r.created_by,c.created_at AS customer_created_at,c.source_ref,
        p.discovery_status,p.discovery_run_id FROM prospect_candidates p
        LEFT JOIN discovery_runs r ON r.id=p.discovery_run_id
        LEFT JOIN customers c ON c.id=p.crm_customer_id
        ORDER BY p.created_at,p.id""")
    for row in rows:
        pid, created, cid, origin, promoted_at, ref, status, rid = row
        t = stamp(created)
        if t is None:
            gaps["candidate_missing_timestamp_all_history"] += 1
            continue
        if not start <= t < end:
            continue
        origins[origin or "unknown"] += 1
        if origin != "daily_acquisition":
            continue
        actors = run_actors.get(rid,set())
        trigger = ("background_verified" if actors == {"orchestrator_background"}
                   else "non_background_verified" if actors and "orchestrator_background" not in actors and "unknown" not in actors
                   else "ambiguous" if actors else "unlinked")
        triggers[trigger] += 1
        source = ROI.candidate_sources(conn,pid)["primary"]["source_key"]
        if source == "unknown":
            gaps["unknown_primary_source"] += 1
        events = defaultdict(list)
        if cid:
            pt = stamp(promoted_at)
            if ref != pid or pt is None or pt < t:
                gaps["unproven_promotion_link"] += 1
            elif cid in linked:
                gaps["duplicate_customer_link"] += 1
            else:
                linked.add(cid)
                events["promoted"].append(pt)
                for draft, approved, sent, bounce in conn.execute(
                    "SELECT created_at,approved_at,sent_at,last_bounce_at FROM email_outbox WHERE customer_id=?", (cid,)):
                    for stage, value in zip(("drafted","approved","sent","bounced"),(draft,approved,sent,bounce)):
                        when = stamp(value)
                        if when and when >= pt:
                            events[stage].append(when)
                        elif value or stage == "drafted":
                            gaps["invalid_"+stage+"_timestamp"] += 1
                for (when,) in conn.execute("SELECT bounced_at FROM email_bounces WHERE customer_id=?", (cid,)):
                    bt=stamp(when)
                    if bt and bt>=pt: events["bounced"].append(bt)
                for direction, kind, intent, when in conn.execute(
                    "SELECT direction,event_type,intent,occurred_at_bj FROM events WHERE customer_id=?", (cid,)):
                    if str(direction).lower() in {"in","inbound"} and kind in REPLY_TYPES and intent not in NON_REPLY:
                        rt=stamp(when)
                        if rt and rt>=pt: events["replied"].append(rt)
                        else: gaps["invalid_reply_timestamp"] += 1
        elif status == "promoted_to_crm":
            gaps["missing_customer_link"] += 1
        items.append((t,source,events,trigger))
    windows={}
    for days in horizons:
        if not isinstance(days,int) or days<=0:
            raise ValueError("positive integer horizons required")
        counts=Counter()
        sources=defaultdict(Counter)
        mature=0
        by_trigger=defaultdict(Counter)
        for t,source,events,trigger in items:
            deadline=t+timedelta(days=days)
            if deadline>as_of: continue
            mature+=1
            by_trigger[trigger]["discovered"]+=1
            sc=sources[source]
            sc["discovered"]+=1
            for stage in STAGES:
                if any(t<=e<=deadline for e in events[stage]):
                    counts[stage]+=1
                    sc[stage]+=1
                    by_trigger[trigger][stage]+=1
        windows[f"D{days}"]={
            "mature_candidates":mature,"immature_candidates":len(items)-mature,
            "metrics":{k:_metric(counts[k],mature) for k in STAGES},
            "trigger_metrics":{k:{"mature_candidates":v["discovered"],"metrics":{stage:_metric(v[stage],v["discovered"]) for stage in STAGES}} for k,v in sorted(by_trigger.items())},
            "draft_coverage":_metric(counts["drafted"],counts["promoted"]),
            "primary_source_counts":{k:dict(v) for k,v in sorted(sources.items())},
        }
    return {"version":"acquisition-cohort-v3","timezone":"Asia/Shanghai",
            "start":start.isoformat(),"end_exclusive":end.isoformat(),"as_of":as_of.isoformat(),
            "origins":dict(origins),"controller_candidates":len(items),"controller_trigger_counts":dict(triggers),"windows":windows,
            "data_gaps":dict(gaps),
            "origin_note":"Controller totals include all controller-created records; only background_verified has exact background step lineage. Manual API excluded; ambiguous/unlinked separately reported.",
            "source_note":"Current primary evidence lineage, not sum of daily ROI snapshots; late evidence may revise attribution.",
            "event_note":"Promotion requires matching source_ref and CRM creation timestamp; sent is not delivery; replies use canonical CRM events. Historical deleted records cannot be reconstructed."}
