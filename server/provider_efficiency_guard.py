"""Durable, conservative AI spend gates (no customer outreach authority).

Subscription usage exhaustion stops ALL Codex requests until the advertised
reset; rejected copies stop repeated identical customer/source/policy inputs.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import fcntl
import tempfile
from contextlib import contextmanager
import json
import os
import re
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

SHANGHAI=ZoneInfo("Asia/Shanghai")
LIMIT_RE=re.compile(r"you.ve hit your usage limit|usage limit reached|"
                    r"usage cap|quota exhausted|out of credits|insufficient credits|"
                    r"purchase more credits",re.I)
RESET_RE=re.compile(r"(?:try again at|resets? at|reset at)\s*"
                    r"(\d{1,2}:\d{2}\s*(?:am|pm)?)",re.I)
COPY_VERSION="retained-copy-guard-v3-unified-mail-gates"
BLOCKED_STATES=("provider_copy_rejected","provider_copy_rejected_cached",
                "copy_policy","approval_policy")
RETIRED_TECHNICAL_APPROVAL_ERROR="缺少本人邮箱签名核验数据库连接"
RETIRED_LEXICAL_BUYER_ERROR="asserted_unverified_customer_demand"
TECHNICAL_RETRY_HOURS=6
MAX_TECHNICAL_APPROVAL_FAILURES=2


def seller_catalogue_revision(conn):
    """Live supplier-master fingerprint; only genuine catalogue mutations
    unlock a previously rejected Provider-copy input, not elapsed time or a
    cosmetic scheduler status. Stable across equivalent SQL row ordering.
    """
    if not isinstance(conn,sqlite3.Connection):
        # Older mock-driven unit fixtures expose execute() but return no
        # iterable SQL cursor. Do not mistake them for live seller evidence.
        return None
    import luoke_business_context as CATALOGUE
    rows=CATALOGUE.allowed_products(conn)
    compact=[{k:row.get(k) for k in
        ('code','name','cas','category','aliases','applications','source')}
        for row in rows]
    import provider_product_identity as IDENTITY
    return hashlib.sha256(json.dumps({"catalogue":sorted(compact,key=lambda x:str(x['code'])),"technical_identity_revision":IDENTITY.revision()},
        sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()


def state_path(settings_path):
    return Path(settings_path).parent/"codex_usage_circuit.json"


def exhausted(message:str)->bool:
    return bool(LIMIT_RE.search(str(message or "")))


class QuotaAdmissionPaused(RuntimeError):
    pass


def _advertised_reset(message,now):
    absolute=re.search(r"(?:try again at|resets? at)\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2}))",str(message),re.I)
    if absolute:
        try:
            until=dt.datetime.fromisoformat(absolute.group(1).replace("Z","+00:00"))
            if until>now:return until.astimezone(SHANGHAI)
        except ValueError:pass
        return None
    found=RESET_RE.search(str(message or ""))
    if found:
        value=" ".join(found.group(1).upper().split())
        try:
            clock=dt.datetime.strptime(value,"%I:%M %p").time() if "M" in value else dt.time.fromisoformat(value)
            until=now.astimezone(SHANGHAI).replace(hour=clock.hour,minute=clock.minute,second=0,microsecond=0)
            if until<=now:until+=dt.timedelta(days=1)
            return until
        except ValueError:pass
    return None


def reset_time(message:str,*,now=None):
    now=now or dt.datetime.now(SHANGHAI)
    return _advertised_reset(message,now) or now+dt.timedelta(hours=2)


def _write_state(settings_path,payload):
    path=state_path(settings_path)
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix=path.name+".",dir=path.parent)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(payload,stream)
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)


def circuit_state(settings_path,*,now=None):
    now=now or dt.datetime.now(SHANGHAI)
    try:
        state=json.loads(state_path(settings_path).read_text(encoding="utf-8"))
        if state.get("recovered_at"):
            recovered=dt.datetime.fromisoformat(state["recovered_at"])
            release_from=dt.datetime.fromisoformat(state["priority_release_from"])
            if recovered.tzinfo is None or release_from.tzinfo is None:raise ValueError("recovery timestamps must include offset")
            end=recovered+dt.timedelta(minutes=10)
            return {"paused":False,"until":None,"phase":"available",
                "recovery_ramp":now<end,"recovery_until":end.isoformat(),
                "priority_release_from":release_from.isoformat(),
                "recovered_at":recovered.isoformat(),
                "priority_max_rank":min(5,max(0,int((now-release_from).total_seconds()//60)))}
        until=dt.datetime.fromisoformat(str(state["until"]))
        if until.tzinfo is None:until=until.replace(tzinfo=SHANGHAI)
        probe_after=dt.datetime.fromisoformat(state["probe_after"]) if state.get("probe_after") else until+dt.timedelta(minutes=2)
        if probe_after.tzinfo is None:probe_after=probe_after.replace(tzinfo=SHANGHAI)
        return {"paused":now<probe_after,"until":until.isoformat(),
                "probe_after":probe_after.isoformat(),
                "phase":"waiting_reset" if now<probe_after else "half_open",
                "priority_release_from":probe_after.isoformat(),
                "priority_max_rank":min(5,max(0,int((now-probe_after).total_seconds()//60))),
                "reason":state.get("reason") or "codex_subscription_usage_limit",
                "last_observed":state.get("observed_at"),
                "backoff_level":int(state.get("backoff_level",0))}
    except FileNotFoundError:
        return {"paused":False,"until":None,"phase":"available"}
    except (OSError,ValueError,TypeError,KeyError):
        return {"paused":True,"until":None,"phase":"state_unreadable",
                "reason":"codex_circuit_state_unreadable"}


def trip(settings_path,message,*,now=None,reason="codex_subscription_usage_limit"):
    if not exhausted(message):return False
    path=state_path(settings_path)
    path.parent.mkdir(parents=True,exist_ok=True)
    with open(path.with_suffix(".state.lock"),"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return _trip_locked(settings_path,message,now=now,reason=reason)


def _trip_locked(settings_path,message,*,now=None,reason="codex_subscription_usage_limit"):
    now=now or dt.datetime.now(SHANGHAI)
    if not exhausted(message):return False
    previous=circuit_state(settings_path,now=now)
    advertised=_advertised_reset(message,now)
    level=min(3,previous.get("backoff_level",-1)+1) if previous.get("phase")=="half_open" else 0
    until=advertised or now+dt.timedelta(hours=(2,4,8,12)[level])
    probe_after=until+dt.timedelta(minutes=2) if advertised else until
    if previous.get("paused") and previous.get("probe_after"):
        probe_after=max(probe_after,dt.datetime.fromisoformat(previous["probe_after"]))
        until=max(until,dt.datetime.fromisoformat(previous["until"]))
    _write_state(settings_path,{"until":until.isoformat(),"probe_after":probe_after.isoformat(),
        "observed_at":now.isoformat(),"reason":reason,"backoff_level":level})
    return True


def recovery_priority(task_name, context=None):
    """Task contract priority, never model-provided priority or content."""
    if task_name in ("analyze_customer_reply_v1","classify_inbound_inquiry_v1","generate_whatsapp_reply_assist_v1"):
        return 0
    if task_name=="generate_opportunity_whatsapp_v1":
        return 1
    if task_name in ("generate_customer_followup_v1","generate_bounce_recovery_whatsapp_v1","extract_bounce_replacement_contacts_v1"):
        return 2
    if task_name=="discover_procurement_contacts_v1":return 3
    if task_name in ("generate_initial_outreach_v1","generate_linkedin_outreach_v1"):return 4
    return 5


def recovery_allows(state,task_name):
    if state.get("paused"):return False
    if state.get("phase")=="half_open" or state.get("recovery_ramp"):
        return recovery_priority(task_name)<=state.get("priority_max_rank",5)
    return True


def _exclusive_needed(state):
    return state.get("phase")=="half_open" or bool(state.get("recovery_ramp"))


@contextmanager
def admission(settings_path, *, manual_test=False):
    """Ordinary admissions share lock; recovery exclusively owns execution."""
    path=state_path(settings_path)
    path.parent.mkdir(parents=True,exist_ok=True)
    before=circuit_state(settings_path)
    exclusive=_exclusive_needed(before) or (manual_test and before.get("paused"))
    with open(path.with_suffix(".lock"),"a") as lock:
        try:fcntl.flock(lock,(fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)|fcntl.LOCK_NB)
        except BlockingIOError as exc:raise QuotaAdmissionPaused("Codex recovery probe in progress; no new call") from exc
        try:
            current=circuit_state(settings_path)
            if (_exclusive_needed(current) or (manual_test and current.get("paused"))) and not exclusive:
                raise QuotaAdmissionPaused("Codex recovery admission changed; no new call")
            yield current if current.get("phase")=="half_open" else None
        finally:fcntl.flock(lock,fcntl.LOCK_UN)


@contextmanager
def manual_test_admission(settings_path):
    """One explicit test per quota scope at a time. Ordinary tasks keep their
    normal admission; a recovering scope is exclusively held by the test."""
    path=state_path(settings_path)
    path.parent.mkdir(parents=True,exist_ok=True)
    with open(path.with_suffix(".manual-test.lock"),"a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:raise QuotaAdmissionPaused("该模型已有连接测试正在执行；本次未调用") from exc
        try:
            with admission(settings_path,manual_test=True):
                state=circuit_state(settings_path)
                if state.get("phase")=="state_unreadable":
                    raise QuotaAdmissionPaused("额度状态文件异常，需核查；本次未调用")
                yield state
        finally:fcntl.flock(lock,fcntl.LOCK_UN)


def finish_manual_test(settings_path,before,*,success,now=None):
    """Only a real successful response proves a previously paused scope recovered.
    A failed manual test never resets or shortens an existing automatic wait."""
    now=now or dt.datetime.now(SHANGHAI)
    current=circuit_state(settings_path,now=now)
    if before.get("phase") not in ("waiting_reset","half_open"):return
    if current.get("last_observed")!=before.get("last_observed") or current.get("phase") not in ("waiting_reset","half_open"):return
    if success:
        release=min(now,dt.datetime.fromisoformat(current["priority_release_from"]))
        _write_state(settings_path,{"recovered_at":now.isoformat(),
            "priority_release_from":release.isoformat(),
            "reason":"confirmed_real_provider_recovery"})
    elif current.get("phase")=="half_open":
        finish_probe(settings_path,current,success=False,now=now,
                     failure_reason="connectivity_probe_failed")


def finish_probe(settings_path,probe,*,success,now=None,failure_reason="codex_subscription_usage_limit"):
    if not probe:return
    current=circuit_state(settings_path,now=now)
    if current.get("last_observed")!=probe.get("last_observed") or current["phase"]!="half_open":return
    if success:
        now=now or dt.datetime.now(SHANGHAI)
        # Retain the proof of a successful real business request across restarts.
        # First five minutes admit progressively lower business tiers; 10 minutes
        # after success, restore the ordinary concurrency budget.
        _write_state(settings_path,{"recovered_at":now.isoformat(),
            "priority_release_from":current["priority_release_from"],
            "reason":"confirmed_real_provider_recovery"})
    else:
        now=now or dt.datetime.now(SHANGHAI)
        level=min(3,probe.get("backoff_level",0)+1)
        until=now+dt.timedelta(hours=(2,4,8,12)[level])
        _write_state(settings_path,{"until":until.isoformat(),"probe_after":until.isoformat(),
            "observed_at":now.isoformat(),"reason":failure_reason,"backoff_level":level})


def audit_outcome(status,error=None,receipt_source=None):
    if status=="error":status="failed"
    if status=="failed":
        if receipt_source=="deduplicated_no_call":
            if "circuit paused" in str(error).lower():return "quota_paused"
            if "uncertain" in str(error).lower() or "corrupted" in str(error).lower():return "result_uncertain"
            return "deduplicated_no_call"
        if exhausted(error):return "quota_exhausted"
    return status


NEUTRAL_OUTCOMES=("quota_exhausted","quota_paused","provider_quota_wait","deduplicated_no_call","result_uncertain","provider_receipt_unsettled")

def audit_rows(conn,*,since,task_name=None):
    fields={r[1] for r in conn.execute("PRAGMA table_info(provider_call_audit)")}
    if not fields:return []
    cols=["id","customer_id","task_name","status","provider_mode","model",
          "started_at","finished_at","error","receipt_source","receipt_id"]
    sql="SELECT "+",".join(c if c in fields else "NULL AS "+c for c in cols)
    sql+=" FROM provider_call_audit WHERE started_at>=?"
    args=[since]
    if task_name:
        sql+=" AND task_name=?";args.append(task_name)
    sql+=" ORDER BY started_at DESC,id DESC"
    rows=[]
    for r in conn.execute(sql,args):
        item=dict(zip(cols,r))
        item["raw_status"]=item["status"]
        item["status"]=audit_outcome(item["status"],item["error"],item["receipt_source"])
        rows.append(item)
    return rows


def audit_counts(rows):
    from collections import Counter
    outcomes=Counter(x["status"] for x in rows)
    return {"audit_records":len(rows),"completed":outcomes["completed"],
            "failed":outcomes["failed"],"quota_exhausted":outcomes["quota_exhausted"],
            "quota_paused":outcomes["quota_paused"],"deduplicated_no_call":outcomes["deduplicated_no_call"],
            "result_uncertain":outcomes["result_uncertain"],
            "cached_or_recovered":sum(x.get("receipt_source") in ("cached","recovered") for x in rows),
            "new_cli_requests":sum(x.get("receipt_source") in ("new_codex_execution","cli_output_recovered","new_antigravity_execution") for x in rows),
            "new_http_requests":sum(x.get("receipt_source")=="new_http_execution" for x in rows),
            "unknown_execution_provenance":sum(not x.get("receipt_source") for x in rows)}

def ensure_tables(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS provider_copy_yield(
        customer_id TEXT NOT NULL,
        task_name TEXT NOT NULL,
        evidence_hash TEXT NOT NULL,
        guard_version TEXT NOT NULL,
        last_outcome TEXT NOT NULL,
        reason TEXT,
        rejected_count INTEGER NOT NULL DEFAULT 0,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        accepted_count INTEGER NOT NULL DEFAULT 0,
        drafted_count INTEGER NOT NULL DEFAULT 0,
        last_attempt_at TEXT,
        next_retry_at TEXT,
        PRIMARY KEY(customer_id,task_name)
    )""")


def evidence_digest(customer,contact,historical,*,prompt_version,model=None,
                    skill_source_revision=None,seller_catalogue_revision=None):
    # Source/policy changes unfreeze the work; current worker clock does not.
    selected={
        "customer":{k:customer.get(k) for k in
                    ("id","name","domain","country","customer_type","updated_at")},
        "contact":{k:contact.get(k) for k in
                   ("id","email","source","role_class","verify_result","verified_at","is_do_not_send")},
        "history":historical,
        "prompt_version":prompt_version,
        "skill_source_revision":skill_source_revision,
        "seller_catalogue_revision":seller_catalogue_revision,
        "guard_version":COPY_VERSION,"model":model,
    }
    return hashlib.sha256(json.dumps(selected,sort_keys=True,
                     default=str,ensure_ascii=False).encode()).hexdigest()


def attempt_allowed_for_row(row,digest,*,now=None):
    """Pure predicate shared by dashboard preview and actual drafting.

    Only an obsolete infrastructure/connection failure can be retried with
    unchanged sources, at most once after six hours. Buyer-fact, DNC, sender
    identity and content-integrity rejections NEVER gain this exception.
    """
    if not row or row["evidence_hash"]!=digest:
        return True
    stamp=now or dt.datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    if row["last_outcome"] in BLOCKED_STATES:
        obsolete=(row["last_outcome"]=="approval_policy" and
                  str(row["reason"] or "")==RETIRED_TECHNICAL_APPROVAL_ERROR)
        obsolete_buyer=(row["last_outcome"]=="provider_copy_rejected" and
                        str(row["reason"] or "")==RETIRED_LEXICAL_BUYER_ERROR)
        if (not (obsolete or obsolete_buyer) or
                int(row["rejected_count"] or 0)>=MAX_TECHNICAL_APPROVAL_FAILURES):
            return False
        try:
            next_time=(dt.datetime.strptime(row["last_attempt_at"],
                       "%Y-%m-%d %H:%M:%S")+
                       dt.timedelta(hours=TECHNICAL_RETRY_HOURS)).strftime(
                           "%Y-%m-%d %H:%M:%S")
            return stamp>=next_time
        except (TypeError,ValueError):
            return False
    return not (row["next_retry_at"] and row["next_retry_at"]>stamp)


def can_attempt(conn,cid,digest,*,now=None,
                task_name="generate_initial_outreach_v1"):
    ensure_tables(conn)
    row=conn.execute(
        "SELECT evidence_hash,last_outcome,reason,rejected_count,last_attempt_at,next_retry_at FROM provider_copy_yield "
        "WHERE customer_id=? AND task_name=?",
        (cid,task_name)).fetchone()
    return attempt_allowed_for_row(row,digest,now=now)


def mark(conn,cid,digest,outcome,*,reason=None,now=None,
         task_name="generate_initial_outreach_v1"):
    if outcome in NEUTRAL_OUTCOMES:return
    if outcome in BLOCKED_STATES:
        import ai_mail_validation_log as VALIDATION
        VALIDATION.record(conn,lane=task_name,
            stage="draft_persist" if outcome=="approval_policy" else "post_provider",
            reasons=[outcome,reason],customer_id=cid,calls=VALIDATION.CALLS.get())
    ensure_tables(conn)
    stamp=now or dt.datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
    old=conn.execute(
        "SELECT evidence_hash,rejected_count,attempt_count,accepted_count,drafted_count "
        "FROM provider_copy_yield WHERE customer_id=? AND task_name=?",
        (cid,task_name)).fetchone()
    same=bool(old and old["evidence_hash"]==digest)
    rejected=(old["rejected_count"] if same else 0)+(outcome in BLOCKED_STATES)
    attempts=(old["attempt_count"] if old else 0)+1
    accepted=(old["accepted_count"] if old else 0)+int(outcome in ("accepted","draft_created"))
    drafted=(old["drafted_count"] if old else 0)+int(outcome=="draft_created")
    # Errors allow future recovery, never hot-loop within current worker cycles.
    delay=dt.timedelta(minutes=30 if outcome in ("provider_error","provider_unavailable") else 0)
    retry=(dt.datetime.strptime(stamp,"%Y-%m-%d %H:%M:%S")+delay).strftime(
        "%Y-%m-%d %H:%M:%S") if delay else None
    conn.execute("""INSERT INTO provider_copy_yield(
      customer_id,task_name,evidence_hash,guard_version,last_outcome,reason,
      rejected_count,attempt_count,accepted_count,drafted_count,last_attempt_at,next_retry_at)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(customer_id,task_name) DO UPDATE SET
        evidence_hash=excluded.evidence_hash,guard_version=excluded.guard_version,
        last_outcome=excluded.last_outcome,reason=excluded.reason,
        rejected_count=excluded.rejected_count,attempt_count=excluded.attempt_count,
        accepted_count=excluded.accepted_count,drafted_count=excluded.drafted_count,
        last_attempt_at=excluded.last_attempt_at,next_retry_at=excluded.next_retry_at""",
        (cid,task_name,digest,COPY_VERSION,outcome,str(reason or "")[:350],
         rejected,attempts,accepted,drafted,stamp,retry))
    conn.commit()


def summary(conn,*,since=None,limit=25):
    since=since or (dt.datetime.now(SHANGHAI)-dt.timedelta(days=7)).strftime(
        "%Y-%m-%d %H:%M:%S")
    calls=audit_rows(conn,since=since)
    exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='provider_copy_yield'").fetchone()
    recent=([dict(x) for x in conn.execute(
        "SELECT * FROM provider_copy_yield ORDER BY last_attempt_at DESC LIMIT ?",
        (max(1,min(int(limit),150)),))] if exists else [])
    by_task={}
    by_customer_rows={}
    for row in calls:
        by_task.setdefault(row["task_name"],[]).append(row)
        if row["customer_id"]:
            by_customer_rows.setdefault((row["customer_id"],row["task_name"]),[]).append(row)
    by_task={k:{"calls":len(v),**audit_counts(v)} for k,v in by_task.items()}
    by_customer=[]
    for (cid,task),records in sorted(by_customer_rows.items(),key=lambda x:-len(x[1]))[:max(1,min(int(limit),150))]:
        counts=audit_counts(records)
        ai_drafts,awaiting=conn.execute("""SELECT
            SUM(CASE WHEN ai_provider IN ('codex','http') THEN 1 ELSE 0 END),
            SUM(CASE WHEN status='awaiting_approval' THEN 1 ELSE 0 END)
            FROM email_outbox WHERE customer_id=? AND created_at>=?""",(cid,since)).fetchone()
        by_customer.append({"customer_id":cid,"task_name":task,"calls":len(records),
            **counts,"ai_drafts_created":ai_drafts or 0,"currently_awaiting_approval":awaiting or 0})
    return {"since":since,"by_task":by_task,"customer_copy_outcomes":recent,
            "by_customer":by_customer,
            "calls_measured":len(calls),"outcomes":audit_counts(calls),
            "exact_tokens_available":False,
            "metric_scope":"CRM Provider audit only, not WebCodex engineering usage"}
