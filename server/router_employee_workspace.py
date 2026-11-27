"""M6-17: employee-safe read-only modules on the ORIGINAL CRM backend.

This router is mounted on the real app but remains inaccessible in ordinary
Alex single-user mode and until explicitly enabled in a fully signed multiuser
environment. It shares company identity and catalog, not private employee
mailboxes. An unsigned/proxy-spoofed user is never trusted.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from fastapi import APIRouter, HTTPException, Request

import company_runtime_scope as SCOPE
import multi_sales_identity as IDENTITY
import multi_sales_company_shared_read as OWNED
import multi_sales_original_tools_read as ORIGINAL_TOOLS
import customer_intake as INTAKE

router=APIRouter(prefix="/api/employee-workspace",tags=["employee-workspace"])


def _actor(request:Request):
    import os
    if os.environ.get("CRM_MULTI_USER_AUTH")!="1" or (
            os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED")!="1"):
        raise HTTPException(423,"Employee workspace is disabled")
    actor=getattr(request.state,"crm_user_id",None)
    role=getattr(request.state,"crm_user_role",None)
    if not actor or role not in ("sales","admin"):
        raise HTTPException(401,"Verified employee identity required")
    return actor,role


def _ro():
    db=SCOPE.selected_db()
    conn=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=6)
    conn.row_factory=sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _verify(conn,actor,role):
    r=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(actor,)).fetchone()
    if not r or r[0]!=role or r[1]!="active":
        raise HTTPException(403,"Employee session revoked")
    return actor


@router.get("/accounts")
def employee_accounts(request:Request):
    actor,role=_actor(request)
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        rows=[dict(r) for r in conn.execute(
            """SELECT a.channel,a.address_normalized AS address,
                      a.verification_status,a.enabled
               FROM channel_accounts a
               JOIN user_channel_bindings b ON b.account_id=a.id
               WHERE b.user_id=? AND b.active=1 AND a.company_id='LANJING'
               ORDER BY a.channel,a.address_normalized""",(actor,),
        )]
    return {"ok":True,"accounts":rows,"read_only":True}


@router.get("/summary")
def summary(request:Request):
    actor,role=_actor(request)
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        result=OWNED.overview(conn,actor)
    result["trial"]=False
    result["mode"]="production_employee_readonly"
    return result


@router.get("/directory")
def directory(request:Request,limit:int=100,offset:int=0):
    """All staff share customer records; ownership controls write/send only."""
    actor,role=_actor(request)
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        return OWNED.directory(conn,actor,limit=limit,offset=offset)


@router.get("/customers/{customer_id}/detail")
def customer_detail(request:Request,customer_id:str):
    actor,role=_actor(request)
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        result=OWNED.customer_detail(conn,actor,customer_id)
    if result is None:
        raise HTTPException(404,"Customer not found")
    return result


@router.get("/intake/capabilities")
def customer_creation_capabilities(request:Request):
    import os
    actor,role=_actor(request)
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
    return {"ok":True,"source":"original_customer_intake",
        "create_customer":os.environ.get("CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED")=="1",
        "preview":True,"company_shared_read":True,
        "owner_rule":"authenticated_creator","sending":False}


@router.get("/intake/preview")
def employee_intake_preview(request:Request,website:str="",name:str=""):
    actor,role=_actor(request)
    values=INTAKE.cleaned(INTAKE.Lead(company_name=name,website=website))
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        duplicate=INTAKE.customer_match(conn,values)
    return {"ok":True,"domain":values["domain"],"name":values["name"],
            "existing_customer_id":duplicate,
            "website_fetched":False,"name_verified":False}


@router.get("/tools/{tool}")
def original_tool_read(request:Request,tool:str,limit:int=100,offset:int=0):
    """Exactly the same guarded read-only tools adapter as Iris pilot."""
    actor,role=_actor(request)
    if tool not in ORIGINAL_TOOLS.LABELS:
        raise HTTPException(404,"Unknown original tool")
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        return ORIGINAL_TOOLS.read(conn,tool,limit=limit,offset=offset,user_id=actor)


@router.get("/{module}")
def employee_module(request:Request,module:str,limit:int=100,offset:int=0):
    actor,role=_actor(request)
    if module not in {"customers","contacts","tasks","quotes","events","outbox"}:
        raise HTTPException(404,"Employee module not enabled")
    with closing(_ro()) as conn:
        _verify(conn,actor,role)
        result=OWNED.collection(conn,actor,module,limit=limit,offset=offset)
    return result
