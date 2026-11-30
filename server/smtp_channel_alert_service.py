"""Durable, account-scoped SMTP incident alerts, independent of send claims."""
from __future__ import annotations
import json
import logging
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from threading import RLock
from contextlib import closing
import sqlite_connection_policy as SQL
import notification_service as NS

KIND="smtp_channel_failure"
PREFIX="smtp-channel:"
WAIT_SECONDS=60
LOCK=RLock()
LOG=logging.getLogger(__name__)

def _path(root):return Path(root)/"smtp_channel_alerts_v1.json"

def _read(root):
    try:
        value=json.loads(_path(root).read_text())
        if not isinstance(value,dict):raise ValueError("invalid SMTP alert state")
        return value
    except FileNotFoundError:return {}

def _save(root,state):
    path=_path(root)
    fd,tmp=tempfile.mkstemp(prefix=".smtp-alert-",dir=path.parent)
    try:
        with os.fdopen(fd,"w") as f:
            json.dump(state,f,separators=(",",":"))
            f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def needs_probe(root,account):
    try:
        with LOCK:return _read(root).get(account,{}).get("wait_since") is not None
    except (OSError,ValueError) as exc:
        LOG.warning("SMTP alert state unavailable: %s",type(exc).__name__)
        return False

def observe(database,root,actor,account,result,*,now=None):
    """Record actual SMTP results or continuous channel unavailability.
    Cached unavailable checks measure duration; never count as extra sends.
    A successful AUTH/NOOP resolves connection incidents, but not repeated
    unknown SMTP submissions, which require a real subsequent acceptance.
    """
    now=float(time.time() if now is None else now)
    with LOCK:
        try:
            all_state=_read(root)
            before=dict(all_state.get(account,{}))
            state=dict(before) if before.get("owner")==actor else {}
            state["owner"]=actor
            status=result.get("status")
            if result.get("smtp_accepted") is True:
                state={"owner":actor,"active":False,"failures":0,"unknown":0}
            elif status=="smtp_channel_wait":
                if state.get("wait_since") is None:state["wait_since"]=now
                if result.get("circuit_open") or now-state["wait_since"]>=WAIT_SECONDS:
                    state["active"]=True
            elif status=="smtp_channel_recovered":
                state.pop("wait_since",None)
                # Keep an incident involving inconclusive submission until a
                # later genuine SMTP acceptance; never resolve mail records.
                state["active"]=bool(state.get("active") and state.get("unknown",0))
                # AUTH is not a successful send. Preserve the consecutive
                # actual failure streak until an accepted message resets it.
            elif result.get("smtp_called") is True and not result.get("ok") and result.get("error_stage") in ("smtp_connect","smtp_delivery"):
                state["failures"]=int(state.get("failures",0))+1
                if result.get("error_stage")=="smtp_delivery":
                    state["unknown"]=int(state.get("unknown",0))+1
                else:
                    if state.get("wait_since") is None:state["wait_since"]=now
                if state["failures"]>=2:state["active"]=True
            else:
                # Gate denial, no due job, IMAP failure, and bounces are not
                # SMTP failures. Retry only a previously recorded projection.
                if not before:return
            if state!=before:
                all_state[account]=state
                _save(root,all_state)
            key=PREFIX+account
            with closing(SQL.read_only(database,timeout=2,rows=True)) as c:
                prev=c.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
            active=bool(state.get("active"))
            if active==bool(prev and not prev["is_resolved"]):return
            with closing(SQL.open_connection(database,mode="rw",timeout=2,rows=True)) as c:
                SQL.begin_write(c)
                prev=c.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(key,)).fetchone()
                row=c.execute("SELECT a.address_normalized,u.display_name FROM channel_accounts a CROSS JOIN crm_users u WHERE a.id=? AND u.id=?",(account,actor)).fetchone()
                label=(row["display_name"] or row["address_normalized"]) if row else actor
                address=row["address_normalized"] if row else account
                if active and not (prev and not prev["is_resolved"]):
                    NS.upsert_notification(c,dedupe_key=key,kind=KIND,severity="error",
                        title=f"澜晶 CRM · {label} SMTP 发送异常",
                        body=f"邮箱账户 {label}（{address}）：连续 SMTP 发送失败或通道持续不可用。请检查网络、VPN、SMTP 认证及熔断状态。未领取的邮件继续等待；投递未知邮件不会自动重发。")
                elif not active and prev and not prev["is_resolved"]:
                    NS.resolve_notification(c,key)
                c.commit()
        except (OSError,ValueError,sqlite3.Error) as exc:
            LOG.warning("SMTP alert projection deferred: %s",type(exc).__name__)
