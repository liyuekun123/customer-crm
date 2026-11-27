"""Verified-admin-only, read-only mail-gate report."""
from __future__ import annotations
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from fastapi import APIRouter,Request
import router_admin_mailbox_m677 as ADMIN
import company_runtime_scope as SCOPE
import lanjing_mail_gate_audit as AUDIT
import lanjing_mail_gate_event_log as EVENTS

router=APIRouter(prefix="/api/admin/mail-gates",tags=["mail-gates"])

@router.get("")
def list_mail_gates(request:Request,days:int=7,page:int=1,
                    page_size:int=25,search:str=""):
    ADMIN._admin(request)
    path=SCOPE.selected_db()
    with closing(SQLITE.read_only(path.resolve(), timeout=5)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return ADMIN._json_no_store(AUDIT.snapshot(
            conn,days=days,page=page,page_size=page_size,search=search))


@router.get('/hits')
def list_mail_gate_hits(request:Request,days:int=7,page:int=1,
                        page_size:int=25,search:str=''):
    ADMIN._admin(request)
    return ADMIN._json_no_store(EVENTS.snapshot(
        days=days,page=page,page_size=page_size,search=search))

@router.get("/ai-validation-failures")
def list_ai_validation_failures(request:Request,days:int=7,page:int=1,
                                page_size:int=25,search:str=""):
    ADMIN._admin(request)
    import ai_mail_validation_log as AI_LOG
    return ADMIN._json_no_store(AI_LOG.snapshot(days=days,page=page,page_size=page_size,search=search))
