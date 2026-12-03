"""Durable, exact-input Codex receipt and cross-process single-flight guard.

The CLI is charged OUTSIDE our SQLite transaction. Exact-once inference is
not guaranteed across crashes or network ambiguity: do not claim otherwise.
Persist the CLI output before returning it to any caller, reuse confirmed
outputs, and quarantine uncertain requests rather than buying them again.
All customer text stays in mode-0700 local spool; audit exposes metadata only.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import fcntl
import json
import os
import re
import time
import uuid
from pathlib import Path

FORMAT_VERSION="codex-receipt-v1"
_MAX_RECEIPT_BYTES=2_000_000
RECOVERY_SETTLE_SECONDS=120
ORPHAN_REVIEW_SECONDS=30*60


class DuplicatePending(RuntimeError):pass
class OutcomeUncertain(RuntimeError):pass
class CircuitPausedNoCall(OutcomeUncertain):pass


def digest_request(*,prompt,task,prompt_version,model,effort,schema):
    encoded=json.dumps({
        "version":FORMAT_VERSION,"prompt":prompt,"task":task,
        "prompt_version":prompt_version,"model":model,"effort":effort,
        "schema":schema,
    },sort_keys=True,ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _write_atomic(path:Path,content:bytes):
    tmp=path.with_name("."+path.name+"."+str(os.getpid())+".tmp")
    fd=os.open(str(tmp),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp,path)
        dr=os.open(str(path.parent),os.O_RDONLY)
        try:os.fsync(dr)
        finally:os.close(dr)
    finally:
        try:tmp.unlink(missing_ok=True)
        except OSError:pass


def _json_bytes(data):
    return json.dumps(data,ensure_ascii=False,sort_keys=True).encode("utf-8")


def _read_json(path:Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _age_seconds(state:dict) -> float:
    try:
        created=dt.datetime.fromisoformat(str(state.get("created_at") or ""))
        if created.tzinfo is None:
            created=created.replace(tzinfo=dt.timezone.utc)
        return max(0.0,(dt.datetime.now(dt.timezone.utc)-created).total_seconds())
    except (ValueError,TypeError):
        return 0.0


def _live_owner(state:dict) -> bool:
    pid=state.get("owner_pid")
    if not isinstance(pid,int) or pid<1:
        return False
    try:
        os.kill(pid,0)
        return True
    except PermissionError:
        return True
    except (OSError,ValueError):
        return False


def inspect(root:Path,prefix:str,*,min_age=ORPHAN_REVIEW_SECONDS) -> dict:
    """Read-only metadata view; never exposes prompt or output text."""
    if not re.fullmatch(r"[a-f0-9]{20}",prefix or ""):
        return {"status":"invalid","can_confirm":False}
    base=Path(root)
    matches=[d for d in base.glob(prefix+"*")
             if d.is_dir() and re.fullmatch(r"[a-f0-9]{64}",d.name)]
    if len(matches)!=1:
        return {"status":"missing_or_ambiguous","can_confirm":False}
    path=matches[0]
    try:meta=_read_json(path/"state.json")
    except (OSError,ValueError):
        return {"status":"invalid_state","can_confirm":False}
    age=_age_seconds(meta)
    candidate_path=path/"cli_result.json"
    has_result=candidate_path.is_file()
    valid_candidate_json=False
    if has_result:
        try:
            parsed=_read_json(candidate_path)
            valid_candidate_json=isinstance(parsed,dict) and bool(parsed)
        except (OSError,ValueError,TypeError):
            valid_candidate_json=False
    status=str(meta.get("status") or "unknown")
    active=_live_owner(meta)
    safe_candidate=status in ("running","uncertain") and age>=min_age and not active
    return {"status":status,"receipt_id":prefix,
            "age_minutes":int(age//60),"candidate_output":valid_candidate_json,
            "owner_process_active":active,
            "can_confirm":safe_candidate and not valid_candidate_json,
            "can_recover_output":safe_candidate and valid_candidate_json}


def archive_for_confirmed_retry(root:Path,prefix:str,*,min_age=ORPHAN_REVIEW_SECONDS,
                                recovery_actor="human"):
    """Quarantine one old, no-output request under a bounded recovery policy.

    Either an owner or CRM's bounded Worker can authorize a second attempt.
    Preserve the old result in a private archive. No provider call here.
    """
    base=Path(root)
    info=inspect(base,prefix,min_age=min_age)
    if not info.get("can_confirm"):
        raise OutcomeUncertain("回执仍在运行、存在可恢复输出或未达到孤儿确认条件")
    path=next(d for d in base.glob(prefix+"*")
              if d.is_dir() and re.fullmatch(r"[a-f0-9]{64}",d.name))
    archive=base/".retry_archive"
    archive.mkdir(mode=0o700,exist_ok=True)
    os.chmod(archive,0o700)
    if len(list(archive.glob(path.name+".*")))>=3:
        raise OutcomeUncertain("此精确请求已达最大重试归档次数（3次），需人工核查")
    destination=archive/(path.name+"."+uuid.uuid4().hex)
    os.replace(path,destination)
    try:
        _write_atomic(destination/"recovery_decision.json",_json_bytes({
            "decision":("crm_worker_bounded_orphan_recovery"
                        if recovery_actor=="lanjing_intake_orphan_receipt_worker"
                        else "user_confirmed_new_paid_attempt_possible"),
            "previous_result":"no_confirmed_cli_output",
            "recovery_actor":recovery_actor,
            "archived_at":dt.datetime.now(dt.timezone.utc).isoformat(),
        }))
    except Exception:
        os.replace(destination,path)
        raise
    return path,destination


def _validate(data,schema):
    """Minimal restrictive validation of the generated structured output."""
    def check(value,rule):
        typ=rule.get("type")
        if typ=="object":
            if not isinstance(value,dict):raise ValueError("expected object")
            required=rule.get("required") or []
            if any(k not in value for k in required):
                raise ValueError("required fields missing")
            if rule.get("additionalProperties") is False:
                if set(value)-set(rule.get("properties") or {}):
                    raise ValueError("unexpected fields")
            for k,v in value.items():
                if k in (rule.get("properties") or {}):
                    check(v,rule["properties"][k])
        if typ=="array":
            if not isinstance(value,list):raise ValueError("expected array")
            for v in value:check(v,rule.get("items") or {})
        if typ=="string" and not isinstance(value,str):
            raise ValueError("expected string")
        if typ=="number" and (isinstance(value,bool) or
                              not isinstance(value,(int,float))):
            raise ValueError("expected number")
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError("unexpected enum value")
        if typ=="number" and not (rule.get("minimum",-float("inf"))<=value<=
                                  rule.get("maximum",float("inf"))):
            raise ValueError("number outside range")
    check(data,schema)
    return data


def _verified_file(path:Path,schema,max_bytes:int):
    if not path.is_file():return None
    if path.stat().st_size>min(max_bytes,_MAX_RECEIPT_BYTES):
        raise ValueError("Provider output too large")
    data=_read_json(path)
    return _validate(data,schema)


def reserve(root:Path,key:str,*,schema,max_bytes:int,allow_new=True):
    base=Path(root)
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    with open(base/("."+key+".lock"),"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return _reserve_locked(root,key,schema=schema,max_bytes=max_bytes,allow_new=allow_new)


def _reserve_locked(root:Path,key:str,*,schema,max_bytes:int,allow_new=True):
    """Atomic claim; returns (path, existing response or None, label).

    Existing response is cryptographically checked. In-flight or unknown
    state cannot launch a second billable call. Stable complete abandoned
    CLI output is recovered only after the settle window.
    """
    base=Path(root)
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    os.chmod(base,0o700)
    path=base/key
    if not allow_new and not path.exists():
        raise CircuitPausedNoCall("Codex usage circuit paused; no new billable call")
    try:
        if not allow_new:raise FileExistsError
        path.mkdir(mode=0o700)
        _write_atomic(path/"state.json",_json_bytes({
            "status":"running","created_at":dt.datetime.now(dt.timezone.utc).isoformat(),
            "key":key,"format":FORMAT_VERSION,"owner_pid":os.getpid()}))
        return path,None,"new"
    except FileExistsError:
        pass
    try:meta=_read_json(path/"state.json")
    except (OSError,ValueError):
        raise OutcomeUncertain("Provider receipt state incomplete; manual verification required")
    if meta.get("key")!=key:
        raise OutcomeUncertain("Provider receipt mismatch")
    if meta.get("status")=="quota_refused":
        if not allow_new:
            raise CircuitPausedNoCall("Codex usage circuit paused; no new billable call")
        archived=base/("quota-refused-"+key+"-"+uuid.uuid4().hex)
        os.rename(path,archived)
        return _reserve_locked(root,key,schema=schema,max_bytes=max_bytes,allow_new=True)
    if meta.get("status")=="completed":
        try:
            reply=(path/"receipt.json").read_bytes()
            if hashlib.sha256(reply).hexdigest()!=meta.get("receipt_sha256"):
                raise ValueError("receipt checksum mismatch")
            parsed=json.loads(reply)
            try:
                response=_validate(parsed,schema)
            except ValueError:
                if isinstance(parsed,dict):
                    response=parsed
                else:
                    raise
            return path,response,"cached"
        except (OSError,ValueError,TypeError) as exc:
            raise OutcomeUncertain("Provider receipt corrupted; no automatic retry") from exc
    # After a worker crash the CLI may have written final output yet the
    # Python caller never saw it. Wait until file stable, validate *before*
    # considering a recovery. Otherwise do not retry an uncertain paid call.
    candidate=path/"cli_result.json"
    if candidate.is_file():
        try:
            age=(dt.datetime.now(dt.timezone.utc).timestamp()-
                 candidate.stat().st_mtime)
            if age>=RECOVERY_SETTLE_SECONDS:
                result=_verified_file(candidate,schema,max_bytes)
                if result is not None:
                    commit(path,result,kind="recovered_after_interruption")
                    return path,result,"recovered"
        except (OSError,ValueError,TypeError):
            pass
    if meta.get("status")=="running":
        if (_age_seconds(meta)>=ORPHAN_REVIEW_SECONDS
                and not _live_owner(meta)):
            uncertain(path,"orphan_without_confirmed_result")
            raise OutcomeUncertain(
                "Previous Provider call has uncertain receipt; explicit owner retry confirmation required")
        raise DuplicatePending("Identical Provider request already in flight or interrupted; no new call")
    raise OutcomeUncertain("Previous Provider call has uncertain receipt; manual verification required")


def commit(path:Path,result:dict,*,kind="received"):
    encoded=_json_bytes(result)
    _write_atomic(path/"receipt.json",encoded)
    _write_atomic(path/"state.json",_json_bytes({
        "status":"completed","key":path.name,"kind":kind,
        "receipt_sha256":hashlib.sha256(encoded).hexdigest(),
        "completed_at":dt.datetime.now(dt.timezone.utc).isoformat(),
        "result_bytes":len(encoded),
    }))


def quota_refused(path:Path,reason:str):
    """Definitive upstream refusal without output or proven local no-call."""
    old=_read_json(path/"state.json")
    _write_atomic(path/"state.json",_json_bytes({
        "status":"quota_refused","key":path.name,"reason":reason,
        "created_at":old.get("created_at"),
        "observed_at":dt.datetime.now(dt.timezone.utc).isoformat()}))


def uncertain(path:Path,reason:str):
    try:
        try:old=_read_json(path/"state.json")
        except (OSError,ValueError):old={}
        _write_atomic(path/"state.json",_json_bytes({
            "status":"uncertain","key":path.name,"reason":str(reason)[:100],
            "created_at":old.get("created_at"),
            "observed_at":dt.datetime.now(dt.timezone.utc).isoformat()}))
    except OSError:pass


def summary(root:Path,*,limit=1600):
    base=Path(root)
    state={"completed":0,"running":0,"uncertain":0,"quota_refused":0,"other":0}
    if not base.is_dir():return {"stored_receipts":0,"by_status":state,
                                 "no_customer_content_exposed":True}
    for index,path in enumerate(base.iterdir()):
        if index>=limit:break
        if not path.is_dir():continue
        try:status=str(_read_json(path/"state.json").get("status") or "other")
        except (OSError,ValueError):status="other"
        state[status if status in state else "other"]+=1
    return {"stored_receipts":sum(state.values()),"by_status":state,
            "no_customer_content_exposed":True,
            "ambiguous_calls_require_review":state["uncertain"]+state["running"]}
