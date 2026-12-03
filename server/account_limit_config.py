"""Owner-local limits. Atomic local configuration with administrator history.
The database connection identifies its own config directory (including tests).
"""
from __future__ import annotations
import contextvars
import contextlib
import database_access as DB_ACCESS
import datetime
import fcntl
import json
import os
from pathlib import Path
import tempfile
import sqlite3

KEYS=("email","whatsapp","procurement_daily","prospect_daily")
MODES=("company","per_account")
PROCUREMENT_OWNER=contextvars.ContextVar("procurement_budget_owner",default=None)

def path(conn):
    explicit=os.environ.get("CRM_ACCOUNT_LIMITS_FILE")
    if explicit:
        return Path(explicit).expanduser().resolve()
    file=DB_ACCESS.main_database_path(conn)
    if file:
        return file.parent/"crm_account_limits.json"
    if DB_ACCESS.db_dialect(conn)=="postgresql" and os.environ.get("CRM_TEST_MODE")!="1":
        import db as CRM_DB
        return Path(CRM_DB.DB_PATH).resolve().parent/"crm_account_limits.json"
    return None

def defaults():
    return {"email":max(1,int(os.getenv("CRM_EMAIL_PENDING_APPROVAL_CAP","10"))),
            "whatsapp":max(1,int(os.getenv("CRM_WHATSAPP_PENDING_APPROVAL_CAP","8"))),
            "procurement_daily":max(0,int(os.getenv("CRM_MAX_NEW_PROVIDER_RESEARCH_CALLS_PER_DAY","12"))),
            "prospect_daily":50}

def enabled(conn):
    return (os.environ.get("CRM_NATIVE_EMPLOYEE_ROUTING")=="1" and
            os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING") or bool(path(conn) and path(conn).exists())

def read(conn):
    p=path(conn)
    if p and p.exists():
        return normalize(json.loads(p.read_text(encoding="utf-8")))
    return {"version":5,"mode":"mixed","modes":{k:("company" if k=="prospect_daily" else "per_account") for k in KEYS},"defaults":defaults(),"history":[]}

def normalize(d):
    """Shared legacy v5 configuration normalization; no I/O."""
    d=dict(d)
    d["defaults"]=validate({"prospect_daily":50,**{k:v for k,v in d["defaults"].items() if k!="total"}})
    legacy=d.get("mode","per_account")
    d["modes"]=validate_modes({"prospect_daily":"company",**{k:v for k,v in d.get("modes",{k:legacy for k in KEYS if k!="prospect_daily"}).items() if k!="total"}})
    d["mode"]=uniform_mode(d["modes"])
    return d


def validate_modes(value):
    if not isinstance(value,dict) or set(value)!=set(KEYS) or any(v not in MODES for v in value.values()):
        raise ValueError("每个功能必须选择全公司限额或员工个人限额")
    return dict(value)

def uniform_mode(modes):
    return next(iter(modes.values())) if len(set(modes.values()))==1 else "mixed"

def validate(value):
    if not isinstance(value,dict) or set(value)!=set(KEYS):
        raise ValueError("必须填写全部四项限额")
    for key in KEYS:
        if type(value[key]) is not int or not 0<=value[key]<=10000:
            raise ValueError("限额必须是0至10000的整数")
    return dict(value)

def accounts(conn,*,repository=None):
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    return [dict(r) for r in repo.active_accounts()]

def active_owner(conn,owner,*,repository=None):
    if not owner:return False
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    return bool(repo.active_owner(owner))

def owner_for_customer(conn,cid,*,repository=None):
    from provider_audit_repository import ProviderAuditRepository
    repo=repository or ProviderAuditRepository(conn)
    row=repo.owner_for_customer(cid)
    return row[0] if row else None

def per_account(conn,key=None):
    if not enabled(conn):return False
    modes=read(conn)["modes"]
    return modes[key]=="per_account" if key else all(v=="per_account" for v in modes.values())

def limits(conn,owner=None):
    # One common set of numbers for all accounts, no individual overrides.
    return dict(read(conn)["defaults"])

def apply_update(d,actor,modes,values,*,stamp=None):
    """Pure configuration/history transition shared by file and PG stores."""
    d=dict(d)
    before={"modes":d["modes"],"limits":d["defaults"]}
    after={"modes":modes,"limits":values}
    old_overrides=d.pop("overrides",{})
    d.update(version=5,mode=uniform_mode(modes),modes=modes,defaults=values)
    if before!=after or old_overrides:
        event={"at":stamp or datetime.datetime.now().isoformat(timespec="seconds"),
            "actor":actor,"action":"scope_and_limits","before":before,"after":after}
        if old_overrides:event["retired_overrides"]=old_overrides
        d["history"]=[*d.get("history",[]),event]
    return d


def update(conn,actor,mode,values):
    p=path(conn)
    if p is None:raise ValueError("数据库配置目录不可用")
    modes=validate_modes({k:mode for k in KEYS} if isinstance(mode,str) else mode)
    values=validate(values)
    fd=os.open(str(p)+".lock",os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        d=read(conn)
        d=apply_update(d,actor,modes,values)
        f,tmp=tempfile.mkstemp(prefix=".account-limits-",dir=p.parent)
        try:
            with os.fdopen(f,"w",encoding="utf-8") as out:
                json.dump(d,out,ensure_ascii=False,indent=2)
                out.flush();os.fsync(out.fileno())
            os.replace(tmp,p)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)
        return d


@contextlib.contextmanager
def procurement_lock(conn,owner,*,session=None):
    """Serialize procurement admission across scope switches and processes."""
    if session is not None:
        with session.procurement_budget_lock(conn) as acquired:
            yield acquired
        return
    if not isinstance(conn,sqlite3.Connection) and not getattr(conn,"_is_pg_compat",False):
        raise RuntimeError("PostgreSQL procurement lock requires an explicit worker session")
    p=path(conn)
    if not enabled(conn) or not p:
        yield True
        return
    fd=os.open(str(p)+".procurement-shared.lock",os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,"a") as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True

def usage_snapshot(conn, *, day=None):
    """Admin read-only usage; coherent ledger snapshot, independent of mode."""
    with DB_ACCESS.read_snapshot(conn):
        return _usage_snapshot(conn,day=day)


def _usage_snapshot(conn, *, day=None):
    import approval_budget_service as B
    import lanjing_procurement_contact_research_service as P
    import prospect_research_continuity as R
    from zoneinfo import ZoneInfo
    stamp=datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
    day=day or stamp.date().isoformat()
    config=read(conn)
    modes=config["modes"]; caps=config["defaults"]
    prospect=R.budget_snapshot(conn,day=day,timezone="Asia/Shanghai",hard_cap=caps["prospect_daily"])
    pending=B.pending_usage(conn)
    research=P.provider_research_usage(conn,day)
    total={**pending["company"],
           "procurement_daily":research["company"]["new_or_uncertain_calls"],
           "prospect_daily":prospect["chargeable_research_events"]}
    roster=[]
    for a in accounts(conn):
        uid=a["id"]
        procurement=research["owners"].get(uid,{})
        personal=pending["owners"].get(uid,{})
        used={"email":personal.get("email",0),
              "whatsapp":personal.get("whatsapp",0),
              "procurement_daily":procurement.get("new_or_uncertain_calls",0),
              "prospect_daily":prospect["owner_usage"].get(uid,0)}
        roster.append({"id":uid,"display_name":a["display_name"],"role":a["role"],
                       "used":used,"procurement_legacy_estimate":procurement.get("legacy_current_owner_estimate",0)})
    other={k:total[k]-sum(a["used"][k] for a in roster) for k in KEYS}
    return {"business_date":day,"timezone":"Asia/Shanghai","as_of":stamp.isoformat(timespec="seconds"),
            "modes":modes,"limits":caps,"accounts":roster,"company_used":total,
            "other_used":other,"prospect_historical_owner_estimates":prospect["historical_owner_estimates"],
            "prospect_unallocated_events":prospect["unallocated_events"]}
