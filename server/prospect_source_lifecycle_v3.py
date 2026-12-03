"""Conservative source scheduling from existing run progress, no schema changes."""
import datetime as dt
import hashlib
import json
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

def observed_domains(domains):
    keys=set()
    for raw in domains or []:
        v=str(raw or "").strip().casefold()
        if not v: continue
        try: host=urlsplit(v if "://" in v else "//"+v).hostname
        except ValueError: continue
        if host: keys.add(host.removeprefix("www."))
    return keys


def fingerprint(domains):
    keys=observed_domains(domains)
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest() if keys else None


NON_FAILURE_SIGNALS={"recovery_compatible","identity_extracted_but_unresolved",
                     "no_company_identity","direct_static_html","direct_provider_no_rows",
                     "no_eligible_plastic_manufacturer","no_buyer_prefilter_matches"}
def attempt_kind(bucket):
    """One shared interpretation of persisted source run evidence."""
    if bucket.get("lifecycle_skipped") or bucket.get("mode")=="not_pilot_ready":
        return "skipped"
    errors=[str(e).strip() for e in bucket.get("errors") or [] if str(e).strip()]
    if bucket.get("scan_failed") or any(e not in NON_FAILURE_SIGNALS for e in errors):
        return "error"
    if int(bucket.get("candidate_created") or 0)>0:
        return "productive"
    if "identity_extracted_but_unresolved" in errors:
        return "identity_unresolved"
    if bucket.get("coverage_truncated"):
        return "partial_coverage"
    if int(bucket.get("resolved_company_domains") or 0)>0 or observed_domains(bucket.get("resolved_domains")):
        return "success"
    if any(int(bucket.get(k) or 0)>0 for k in ("fetched","identity_extracted","source_pool_scanned")):
        return "identity_unresolved"
    return "empty"

def _obj(value):
    try:
        x=json.loads(value or "{}")
        return x if isinstance(x,dict) else {}
    except (ValueError,TypeError): return {}

def source_state(conn, source_id, country, *, as_of=None, exclude_run_id=None):
    now=as_of or dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if now.tzinfo: now=now.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    start=(now-dt.timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
    from database_access import sql_for
    history=[]
    # exact source identity and country, not source snapshot totals
    for rid,ended,raw in conn.execute(
        sql_for(
            conn,
            sqlite="""SELECT id,completed_at,progress_json FROM discovery_runs
                WHERE created_by='daily_acquisition' AND status='completed'
                AND completed_at>=? AND completed_at<=?
                AND json_valid(country_scope) AND json_valid(progress_json)
                AND EXISTS (SELECT 1 FROM json_each(country_scope) WHERE lower(trim(value))=lower(trim(?)))
                AND EXISTS (SELECT 1 FROM json_each(progress_json,'$.source_pilot_stats') WHERE key=?)
                ORDER BY completed_at DESC,id DESC""",
            pg="""SELECT id,completed_at,progress_json FROM discovery_runs
                WHERE created_by='daily_acquisition' AND status='completed'
                AND completed_at>=%s AND completed_at<=%s
                AND pg_input_is_valid(country_scope,'jsonb')
                AND pg_input_is_valid(progress_json,'jsonb')
                AND jsonb_typeof(country_scope::jsonb)='array'
                AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(country_scope::jsonb) v WHERE lower(trim(v))=lower(trim(%s)))
                AND jsonb_typeof(progress_json::jsonb->'source_pilot_stats')='object'
                AND jsonb_exists(progress_json::jsonb->'source_pilot_stats',%s)
                ORDER BY completed_at DESC,id DESC""",
        ),
        (start,now.strftime("%Y-%m-%d %H:%M:%S"),country,source_id),
    ):
        if rid==exclude_run_id: continue
        b=(_obj(raw).get("source_pilot_stats") or {}).get(source_id)
        if not isinstance(b,dict) or b.get("lifecycle_skipped"): continue
        if not b.get("mode") or b.get("mode")=="not_pilot_ready": continue
        try: ended=dt.datetime.fromisoformat(ended)
        except (TypeError,ValueError): continue
        f=fingerprint(b.get("resolved_domains"))
        failed=attempt_kind(b)=="error"
        # Unknown coverage and empty/error responses never prove exhaustion.
        state="failure" if failed else "productive" if int(b.get("candidate_created") or 0)>0 else "observed" if f else "coverage_unknown"
        cursor=b.get("scan_cursor")
        if cursor is None: cursor=(b.get("lifecycle") or {}).get("scan_cursor")
        if b.get("coverage_truncated") and state!="failure":
            state="partial_coverage"
        history.append((ended,state,f,rid,cursor))
        if len(history)>=5: break
    if not history: return {"state":"new","active":False}
    ended,state,f,rid,cursor=history[0]
    streak=0
    for _,st,fp,_,_ in history:
        if st!="observed" or not f or fp!=f: break
        streak+=1
    minutes=30 if state=="failure" else 60 if state=="coverage_unknown" else 0
    if state=="partial_coverage" or (cursor and not cursor.get("cycle_complete") and state not in {"failure","productive"}):
        state="partial_coverage";minutes=0
        # A cap can keep the same unconsumed window indefinitely. Back off
        # only an actually identical window, retain the cursor and retry;
        # a progressing cursor must never be penalized.
        partial_streak=0
        for _,st,fp,_,cur in history:
            if st!="partial_coverage" or not f or fp!=f or cur!=cursor:break
            partial_streak+=1
        if partial_streak>=2:
            state="partial_window_retry";minutes=120 if partial_streak>=3 else 60
    elif streak>=3: state="repeated_result";minutes=24*60
    elif streak>=2: state="repeated_result";minutes=6*60
    until=ended+dt.timedelta(minutes=minutes)
    return {"state":state,"active":bool(minutes and now<until),"next_scan_after":until.isoformat(),
        "last_run_id":rid,"fingerprint":f,"scan_cursor":cursor,"identical_zero_yield_observations":streak,
        "coverage_complete":False,"scope":country,"rescan_mode":"bounded_probe"}


def scan_window(rows, cap, cursor=None):
    """Resume a bounded identity sample; pool changes restart safely.
    cycle_complete means current observed pool only, not all directory pages.
    """
    rows=list(rows)
    cap=max(1,int(cap))
    identity=[str(r.get("profile_url") or r.get("website") or r.get("company_name") or r.get("record_id") or "") for r in rows]
    pool=hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()
    old=cursor or {}
    offset=int(old.get("offset") or 0) if old.get("pool_fingerprint")==pool else 0
    if offset<0 or offset>=len(rows): offset=0
    selected=rows[offset:offset+cap]
    end=offset+len(selected)
    return selected,{"offset":end if end<len(rows) else 0,"cycle_complete":end>=len(rows),
                     "pool_fingerprint":pool,"observed_pool_size":len(rows)}


def preserve_unconsumed_cursor(bucket):
    """A result cap is not proof of source exhaustion; retry the same window."""
    if int(bucket.get("offered_rows") or 0)>int(bucket.get("evaluated_rows") or 0):
        bucket["coverage_truncated"]=True
        bucket["scan_cursor"]=(bucket.get("lifecycle") or {}).get("scan_cursor") or {}
        return True
    return False
