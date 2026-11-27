"""M6-08 tightly scoped internal service assertions.

Independent HMAC secret, never a CRM employee identity. Only the read-only
inbox monitoring GET is authorized; other business/approval endpoints ALWAYS
require a real signed employee session. No secret configured = fail closed.
"""
from __future__ import annotations
import hashlib
import hmac
import os
import time

SERVICE_ID="lanjing-inbox-worker"
TARGET="/api/internal/multi-sales/inbox-status"
HEADERS=("x-crm-service-id","x-crm-service-time","x-crm-service-mac")
MAX_SKEW=30


class ServiceAssertionError(ValueError):
    pass


def enabled():
    return os.environ.get("CRM_MULTI_USER_AUTH")=="1" and os.environ.get(
        "CRM_INTERNAL_SERVICE_AUTH")=="1"


def secret():
    value=os.environ.get("CRM_INTERNAL_SERVICE_SECRET","")
    if len(value)<32:
        raise ServiceAssertionError("Distinct internal service secret not configured")
    session=os.environ.get("CRM_GATEWAY_SESSION_SECRET","")
    if session and hmac.compare_digest(value,session):
        raise ServiceAssertionError("Internal service secret must differ from login secret")
    return value


def _mac(*,method,target,body,identity,timestamp,key):
    if method.upper()!="GET" or target!=TARGET or identity!=SERVICE_ID or body:
        raise ServiceAssertionError("Service identity is limited to exact read-only inbox status")
    raw="\n".join((method.upper(),target,identity,str(timestamp),
                   hashlib.sha256(body).hexdigest())).encode()
    return hmac.new(key.encode(),raw,hashlib.sha256).hexdigest()


def sign(*,method="GET",target=TARGET,body=b"",timestamp=None,key=None):
    s=secret() if key is None else key
    ts=int(time.time()) if timestamp is None else int(timestamp)
    return {HEADERS[0]:SERVICE_ID,HEADERS[1]:str(ts),
            HEADERS[2]:_mac(method=method,target=target,body=body,
                            identity=SERVICE_ID,timestamp=ts,key=s)}


def verify(*,method,target,body,headers,now=None):
    if not enabled():raise ServiceAssertionError("Internal service identity disabled")
    tsraw=str(headers.get(HEADERS[1],""))
    try:ts=int(tsraw)
    except (ValueError,TypeError) as exc:raise ServiceAssertionError("Invalid service timestamp") from exc
    if abs(int(time.time() if now is None else now)-ts)>MAX_SKEW:
        raise ServiceAssertionError("Expired service signature")
    identity=str(headers.get(HEADERS[0],""))
    actual=str(headers.get(HEADERS[2],""))
    expected=_mac(method=method,target=target,body=body,
                  identity=identity,timestamp=ts,key=secret())
    if not hmac.compare_digest(actual,expected):
        raise ServiceAssertionError("Invalid internal service assertion")
    return {"service_id":SERVICE_ID,"scope":"inbox.monitor.read"}
