"""One canonical customer-profile contract for the original CRM and employees.

The legacy original CRM route and the signed multi-user route call the same
pure DB mutation.  The signed caller performs owner/role authorization
BEFORE calling this; a shared customer profile is readable by active staff
but can only be changed by its assigned owner.
"""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field

import services as AUDIT
from db import now_str


class ProfileIn(BaseModel):
    markdown: str=Field(max_length=200000)
    mode: str="replace"
    heading: Optional[str]=Field(default=None,max_length=200)
    reason: Optional[str]=Field(default=None,max_length=300)
    # Source-only historical imports must not be mistaken for completed
    # independently verified research or advance the customer lifecycle.
    preserve_status: bool=False


def read(conn,cid:str):
    row=conn.execute(
        "SELECT id,name,profile_md,updated_at FROM customers WHERE id=?",
        (cid,)).fetchone()
    if not row:
        raise HTTPException(404,"客户不存在")
    md=row["profile_md"] or ""
    return {"id":cid,"name":row["name"],"length":len(md),
            "updated_at":row["updated_at"],"markdown":md}


def write(conn,cid:str,payload:ProfileIn,*,actor:str):
    """Write and audit in caller's existing transaction. Never commits here."""
    if payload.mode not in ("replace","append"):
        raise HTTPException(400,"mode 需为 replace 或 append")
    row=conn.execute(
        "SELECT profile_md,status FROM customers WHERE id=?",
        (cid,)).fetchone()
    if not row:
        raise HTTPException(404,"客户不存在")
    old=row["profile_md"] or ""
    if payload.mode=="replace":
        new=payload.markdown
    else:
        head=(payload.heading or now_str()[:10]).strip()
        if not head:
            raise HTTPException(422,"追加资料标题不能为空")
        new=(old.rstrip()+f"\n\n## {head}\n\n"+payload.markdown.lstrip()
             if old.strip() else payload.markdown)
    if len(new)>250000:
        raise HTTPException(422,"客户背调资料超过最大长度")
    if new==old:
        return {"ok":True,"id":cid,"mode":payload.mode,
                "before_len":len(old),"after_len":len(new),
                "changed":False}
    stamp=now_str()
    conn.execute("UPDATE customers SET profile_md=?,updated_at=? WHERE id=?",
                 (new,stamp,cid))
    AUDIT.log_change(conn,"customers",cid,"profile_md",
                     f"{len(old)} 字",f"{len(new)} 字",
                     reason=payload.reason or f"背调资料 {payload.mode}",
                     actor=actor)
    if (not payload.preserve_status and new.strip()
            and row["status"] in ("待背调","背调中")):
        next_status="背调完成，待发送确认"
        conn.execute("UPDATE customers SET status=?,updated_at=? WHERE id=?",
                     (next_status,stamp,cid))
        AUDIT.log_change(conn,"customers",cid,"status",row["status"],
                         next_status,
                         reason="正式背调资料已写入，推进至待发送确认",
                         actor=actor)
    return {"ok":True,"id":cid,"mode":payload.mode,
            "before_len":len(old),"after_len":len(new),
            "changed":True}
