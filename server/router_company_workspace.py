"""Read-only access to isolated Lanjing status and legacy Luoke knowledge.

Sensitive customer data endpoints accept only loopback calls. External iPhone
users must pass through the existing authenticated CRM HTTPS gateway, which
forwards to 127.0.0.1. No writes, queue actions, or credential exchange here.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
import lanjing_legacy_workspace_views as WORKSPACES

router=APIRouter(prefix="/api/workspaces",tags=["business-workspaces"])


def require_authenticated_gateway_path(request:Request):
    peer=(request.client.host if request.client else "") or ""
    if peer not in {"127.0.0.1","::1"}:
        raise HTTPException(403,"Workspaces require the authenticated CRM gateway")


@router.get("")
def workspace_status(request:Request):
    require_authenticated_gateway_path(request)
    try:
        return WORKSPACES.overview()
    except FileNotFoundError as exc:
        raise HTTPException(503,"Lanjing workspace initialization pending") from exc


@router.get("/knowledge/search")
def workspace_knowledge_search(request:Request,q:str="",limit:int=25):
    require_authenticated_gateway_path(request)
    try:
        return WORKSPACES.search(q,limit=limit)
    except FileNotFoundError as exc:
        raise HTTPException(503,"Customer knowledge index not initialized") from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc


@router.get("/knowledge/customers/{legacy_customer_id}")
def workspace_legacy_customer(request:Request,legacy_customer_id:str,max_evidence:int=25):
    require_authenticated_gateway_path(request)
    try:
        return WORKSPACES.detail(legacy_customer_id,max_evidence=max_evidence)
    except FileNotFoundError as exc:
        raise HTTPException(503,"Customer knowledge index not initialized") from exc
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404,"Historical customer not found") from exc
