"""Trusted-local-network entry to the Lanjing CRM, without an extra login.

The full CRM always listens on 127.0.0.1:4180. This LAN-only gateway binds
exactly the host's active Wi-Fi IPv4 address on the same port. Do not bind
0.0.0.0 and do not expose this unprotected gateway via Tailscale Funnel.
"""
from __future__ import annotations

import ipaddress
import os
import re
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response

DROP_REQ={"connection","keep-alive","proxy-authenticate","proxy-authorization",
          "te","trailer","transfer-encoding","upgrade","host","content-length",
          "authorization","x-forwarded-for","x-forwarded-host","x-forwarded-proto"}
DROP_RESP={"connection","keep-alive","proxy-authenticate","proxy-authorization",
           "te","trailer","transfer-encoding","upgrade","content-length","content-encoding"}
METHODS=["GET","HEAD","POST","PUT","PATCH","DELETE","OPTIONS"]


_READ_ONLY_HISTORY = re.compile(r"^/api/lanjing/accounts/CUS-[0-9]+/(?:historical-context|luoke-archive)$")


def is_read_only_historical_route(method: str, path: str) -> bool:
    """Only account-bound read-only archive APIs (never shared search or writes)."""
    return method.upper() in {"GET", "HEAD"} and bool(_READ_ONLY_HISTORY.fullmatch(path))


def permitted_peer(ip: str, lan_cidr: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(lan_cidr, strict=False)
    except (ValueError, TypeError):
        return False


def create_app(*, lan_cidr: str|None=None, upstream: str|None=None,
               transport: httpx.AsyncBaseTransport|None=None) -> FastAPI:
    lan_cidr=lan_cidr or os.environ.get("CRM_LAN_CIDR","")
    if not lan_cidr:
        raise RuntimeError("CRM LAN gateway needs a LAN CIDR")
    network=ipaddress.ip_network(lan_cidr, strict=False)
    if network.version!=4 or not network.is_private or network.prefixlen<24:
        raise RuntimeError("CRM LAN gateway only allows a private IPv4 /24 or smaller subnet")
    target=upstream or "http://127.0.0.1:4180"
    if target!="http://127.0.0.1:4180":
        raise RuntimeError("LAN gateway upstream must be the isolated CRM loopback service")
    client=httpx.AsyncClient(base_url=target,follow_redirects=False,
        timeout=httpx.Timeout(900.0),transport=transport,trust_env=False)

    @asynccontextmanager
    async def lifespan(_:FastAPI):
        try:
            yield
        finally:
            await client.aclose()

    app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)

    @app.api_route("/{path:path}",methods=METHODS)
    async def proxy(path:str, request:Request):
        peer=request.client.host if request.client else ""
        if not permitted_peer(peer,lan_cidr):
            return Response("LAN access only",status_code=403,media_type="text/plain")
        headers={k:v for k,v in request.headers.items() if k.lower() not in DROP_REQ}
        # The upstream only listens on loopback. Its historical read guard
        # permits loopback, while Uvicorn normally replaces client.host with
        # X-Forwarded-For. LAN /24 peers already passed the gateway check, so
        # for these TWO customer-scoped READ endpoints retain the loopback
        # identity; keep the original forwarding for all other paths.
        archive_read = is_read_only_historical_route(request.method, "/" + path)
        if not archive_read:
            headers["x-forwarded-for"]=peer
        headers["x-forwarded-host"]=request.headers.get("host","")
        headers["x-forwarded-proto"]="http"
        endpoint="/"+path
        if request.url.query:
            endpoint+="?"+request.url.query
        try:
            upstream_response=await client.request(request.method,endpoint,
                content=await request.body(),headers=headers)
        except httpx.HTTPError:
            return Response("Local CRM unavailable",status_code=502,media_type="text/plain")
        response=Response(content=upstream_response.content,
            status_code=upstream_response.status_code)
        for key,value in upstream_response.headers.multi_items():
            if key.lower() not in DROP_RESP:
                response.headers.append(key,value)
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["X-Frame-Options"]="DENY"
        response.headers["Referrer-Policy"]="same-origin"
        response.headers["Cache-Control"]="no-store"
        return response

    return app
