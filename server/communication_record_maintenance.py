"""Unified, provenance-safe customer communication maintenance.

Use existing append-only change_log rows as the communication-note ledger.
No event schema migration, source rewrite, synthetic sent receipt or cadence
change. These notes are intentionally NOT transport evidence.
"""
from __future__ import annotations

import sqlite3
from pydantic import BaseModel, Field
from fastapi import HTTPException

import customer_manual_event_m704 as MANUAL
import multi_sales_private_channels as PRIVATE
import multi_sales_team_timeline_m686 as TEAM
import services as AUDIT

NOTE_FIELD = "communication_context_note"


class MaintenanceIn(BaseModel):
    data: dict = Field(default_factory=dict)
    note: str | None = Field(default=None, max_length=4000)
    reason: str | None = Field(default=None, max_length=300)


def _record(conn: sqlite3.Connection, uid: str, eid: str):
    row=conn.execute("""SELECT e.*,c.owner_user_id,c.excluded,c.merged_into
        FROM events e JOIN customers c ON c.id=e.customer_id
        WHERE e.id=?""",(eid,)).fetchone()
    if row is None:
        raise HTTPException(404,"沟通记录不存在")
    if row["owner_user_id"]!=uid or row["excluded"] or row["merged_into"]:
        raise HTTPException(403,"仅客户当前负责人可以维护沟通记录")
    user=conn.execute("SELECT status,role FROM crm_users WHERE id=?",(uid,)).fetchone()
    if not user or user["status"]!="active" or user["role"] not in ("admin","sales"):
        raise HTTPException(403,"账号无权限")
    # A company customer can include another person's private channel events.
    # Only annotate events visible through the same timeline projection.
    pred,args=PRIVATE.event_row(conn,uid,"e")
    visible=conn.execute("SELECT 1 FROM events e WHERE e.id=? AND "+pred,
                         (eid,*args)).fetchone()
    if not visible and row["channel"]=="email":
        visible=any(x["id"]==eid for x in TEAM.correspondence(
            conn,uid,row["customer_id"]))
    if not visible:
        raise HTTPException(403,"无权维护不属于本人可见范围的渠道沟通记录")
    return row


def maintain(conn: sqlite3.Connection, uid: str, eid: str,
             payload: MaintenanceIn) -> dict:
    row=_record(conn,uid,eid)
    data=payload.data or {}
    source=str(row["source"] or "")
    signed_manual=source.startswith((MANUAL.PREFIX_PRIVATE,MANUAL.PREFIX_PUBLIC))
    if data and not signed_manual and source!="手工登记":
        raise HTTPException(409,"渠道原始邮件或消息不能被改写；请在补充说明中登记更正")
    changed=0
    if data:
        result=MANUAL.edit_note(conn,uid,eid,
            MANUAL.ManualEventPatch(data=data,
                reason=payload.reason or "沟通记录维护：人工登记更正，保留历史"),
            actor=uid)
        changed=result.get("changed",0)
    note=(payload.note or "").strip()
    if not note and not changed:
        return {"ok":True,"unchanged":True,"event_id":eid}
    if note:
        # Append-only annotation. It never changes the event body, timestamp,
        # source, transport references, customer status or scheduling rules.
        AUDIT.log_change(conn,"events",eid,NOTE_FIELD,None,note,
            reason=payload.reason or "员工补充沟通背景；非收发通道回执",
            actor=uid,evidence={"record_type":"human_communication_annotation",
                                "verified_send":False,"verified_reply":False})
    return {"ok":True,"event_id":eid,"fields_changed":changed,
            "note_added":bool(note),"status_changed":False,
            "verified_send":False,"verified_reply":False}


def attach_notes(conn: sqlite3.Connection, uid: str, events: list[dict]) -> list[dict]:
    """Attach only the signed viewer's notes to events already visible to them."""
    if not events:return events
    ids=[str(e["id"]) for e in events if e.get("id")]
    if not ids:return events
    sql="""SELECT id,entity_id,new_value,actor,changed_at
        FROM change_log WHERE entity='events' AND field=?
          AND actor=? AND entity_id IN ("""+",".join("?" for _ in ids)+""")
        ORDER BY id ASC LIMIT 500"""
    by_event={}
    for row in conn.execute(sql,(NOTE_FIELD,uid,*ids)):
        by_event.setdefault(row["entity_id"],[]).append({
            "id":row["id"],"body":row["new_value"],
            "created_at":row["changed_at"],"actor":row["actor"],
            "source":"manual_annotation_unverified"})
    return [{**event,"communication_notes":by_event.get(event["id"],[])}
            for event in events]
