"""Account-bound CRM API tokens. The downstream web API remains sole policy authority."""
from __future__ import annotations
import datetime as dt
import hashlib
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from fastapi import HTTPException
import services as AUDIT

_RAW = re.compile(r"ljapi_[A-Za-z0-9_-]{36,160}\Z")
_ID = re.compile(r"api_[0-9a-f]{20}\Z")
_LABEL = re.compile(r"crm_api_v1:(\d+):(.+)\Z")
_NAME = re.compile(r"[\w ._\-()\u4e00-\u9fff]{1,70}\Z")

def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def _connection(path, *, readonly=False):
    from database_engine_config import selected_engine
    if selected_engine() == "postgresql":
        import database_access as DB_ACCESS
        if readonly:
            return DB_ACCESS.open_readonly(timeout=8, rows=True)
        import db as CRM_DB
        return CRM_DB.get_conn()
    p=Path(path).expanduser().resolve(strict=True)
    conn=(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=8) if readonly
          else sqlite3.connect(str(p),timeout=8))
    conn.row_factory=sqlite3.Row
    if readonly: conn.execute("PRAGMA query_only=ON")
    else: conn.execute("PRAGMA busy_timeout=8000")
    return conn

def _actor(conn,uid):
    u=conn.execute("SELECT role,status,session_version FROM crm_users WHERE id=?",
                   (uid,)).fetchone()
    if not u or u["status"]!="active" or u["role"] not in ("sales","admin"):
        raise HTTPException(403,"当前账号无权管理 CRM API Token")
    return u

def issue(path,uid,*,name,valid_days=30):
    name=str(name or "").strip()
    if not _NAME.fullmatch(name): raise HTTPException(422,"Token 名称不合法")
    if type(valid_days) is not int or not 1<=valid_days<=90:
        raise HTTPException(422,"有效期须为 1–90 天")
    with closing(_connection(path)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            actor=_actor(conn,uid)
            existing=conn.execute("""SELECT count(*) FROM crm_integration_tokens
                WHERE owner_user_id=? AND id LIKE 'api_%' AND revoked_at IS NULL
                AND expires_at>?""",(uid,_now())).fetchone()[0]
            if existing>=10: raise HTTPException(409,"有效 CRM API Token 已达 10 个")
            secret="ljapi_"+secrets.token_urlsafe(36)
            token_id="api_"+secrets.token_hex(10)
            expiry=(dt.datetime.now()+dt.timedelta(days=valid_days)).strftime(
                "%Y-%m-%d %H:%M:%S")
            conn.execute("""INSERT INTO crm_integration_tokens
                (id,owner_user_id,label,token_hash,permission,daily_limit,created_at,expires_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (token_id,uid,f"crm_api_v1:{actor['session_version']}:{name}",
                 hashlib.sha256(secret.encode()).hexdigest(),"direct",0,_now(),expiry))
            AUDIT.log_change(conn,"crm_integration_tokens",token_id,"created_at",
                None,_now(),reason="本人签发与网页登录权限一致的 CRM API Token",actor=uid)
            conn.commit()
            return {"id":token_id,"name":name,"token":secret,"expires_at":expiry}
        except Exception:
            conn.rollback()
            raise

def list_owned(path,uid):
    with closing(_connection(path,readonly=True)) as conn:
        _actor(conn,uid)
        rows=conn.execute("""SELECT id,label,created_at,expires_at,revoked_at,
            last_used_at,total_calls FROM crm_integration_tokens
            WHERE owner_user_id=? AND id LIKE 'api_%'
            ORDER BY created_at DESC,id DESC""",(uid,)).fetchall()
        tokens=[]
        for row in rows:
            match=_LABEL.fullmatch(row["label"])
            if match and _ID.fullmatch(row["id"]):
                tokens.append({"id":row["id"],"name":match[2],
                    **{k:row[k] for k in ("created_at","expires_at",
                                         "revoked_at","last_used_at","total_calls")},
                    "expired":row["expires_at"]<=_now()})
        return {"tokens":tokens}

def revoke(path,uid,token_id):
    if not _ID.fullmatch(token_id): raise HTTPException(404,"Token 不存在")
    with closing(_connection(path)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _actor(conn,uid)
            row=conn.execute("""SELECT label FROM crm_integration_tokens
                WHERE id=? AND owner_user_id=?""",(token_id,uid)).fetchone()
            if not row or not _LABEL.fullmatch(row["label"]):
                raise HTTPException(404,"Token 不存在")
            old=conn.execute("SELECT revoked_at FROM crm_integration_tokens WHERE id=?",
                             (token_id,)).fetchone()[0]
            if old:
                return {"ok":True,"token_id":token_id,"revoked":True}
            stamp=_now()
            conn.execute("""UPDATE crm_integration_tokens SET revoked_at=?
                WHERE id=? AND owner_user_id=? AND revoked_at IS NULL""",
                (stamp,token_id,uid))
            AUDIT.log_change(conn,"crm_integration_tokens",token_id,"revoked_at",
                None,stamp,reason="本人撤销 CRM API Token",actor=uid)
            conn.commit()
            return {"ok":True,"token_id":token_id,"revoked":True}
        except Exception:
            conn.rollback()
            raise

def verify(path,authorization):
    parts=str(authorization or "").split(" ",1)
    if len(parts)!=2 or parts[0].lower()!="bearer" or not _RAW.fullmatch(parts[1]):
        return None
    digest=hashlib.sha256(parts[1].encode()).hexdigest()
    try:
        with closing(_connection(path,readonly=True)) as conn:
            row=conn.execute("""SELECT t.id,t.label,t.owner_user_id,u.role,
                u.status,u.session_version FROM crm_integration_tokens t
                JOIN crm_users u ON u.id=t.owner_user_id
                WHERE t.token_hash=? AND t.id LIKE 'api_%' AND t.permission='direct'
                AND t.revoked_at IS NULL AND t.expires_at>?""",
                (digest,_now())).fetchone()
            if not row or not _ID.fullmatch(row["id"]): return None
            match=_LABEL.fullmatch(row["label"])
            if (not match or int(match[1])!=row["session_version"] or
                    row["status"]!="active" or row["role"] not in ("sales","admin")):
                return None
            return {"id":row["id"],"owner_user_id":row["owner_user_id"]}
    except (OSError,sqlite3.Error,ValueError):
        return None

def record_use(path,token_id):
    """Best-effort token usage audit; never fail business request on counter errors."""
    try:
        with closing(_connection(path)) as conn:
            conn.execute("""UPDATE crm_integration_tokens
                SET last_used_at=?,total_calls=total_calls+1
                WHERE id=? AND revoked_at IS NULL""",(_now(),token_id))
            conn.commit()
    except (OSError,sqlite3.Error):
        pass
