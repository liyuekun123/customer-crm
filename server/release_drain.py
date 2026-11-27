"""Cooperative release barrier: new units refuse admission, admitted units finish.
Separate from business automation and transport authority. Never edits queues.
POSIX flock is kernel-owned, so process death cannot leave a fake active lease.
"""
from __future__ import annotations
import contextlib
import fcntl
import json
import os
from pathlib import Path
import sys

VERSION = 1
ROOT = Path(__file__).resolve().parents[1]/"runtime"/"release_drain"
SERVICES = ("crm", "hub")

def paths(service, root=None):
    if service not in SERVICES: raise ValueError("unknown release service")
    root=Path(root or ROOT)
    return root/(service+".hold"),root/(service+".lock")

def isolated_test():
    return str(os.environ.get("CRM_TEST_MODE") or "").lower() in {"1","true","yes","on"} or any("unittest" in x.lower() or "pytest" in x.lower() or Path(x).name.startswith("test_") for x in sys.argv)

def holding(service, root=None):
    if root is None and isolated_test(): return False
    marker,_=paths(service,root)
    return marker.exists() or marker.is_symlink()

def open_lock(path):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    return os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)

@contextlib.contextmanager
def admission(service, *, root=None):
    if root is None and isolated_test():
        yield True
        return
    marker,lock=paths(service,root)
    if holding(service,root):
        yield False
        return
    fd=open_lock(lock)
    try:
        try: fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        # Close the check/lock race: controller sets marker BEFORE waiting
        # for exclusive ownership. Existing holders can finish normally.
        yield not holding(service,root)
    finally:
        os.close(fd)

def run(service, fn, *args, **kwargs):
    with admission(service) as allowed:
        if allowed:return fn(*args,**kwargs)
    return {"ok":True,"skipped":"release_drain","claimed":0}

class BarrierASGI:
    """Wrap the outermost app, including native employee and legacy routes."""
    def __init__(self,app,service,root=None):
        self.app=app
        self.service=service
        self.root=root
    def __getattr__(self,key):
        return getattr(self.app,key)
    async def __call__(self,scope,receive,send):
        if scope["type"]!="http":
            return await self.app(scope,receive,send)
        path=scope.get("path")
        if path=="/__release_drain_health":
            client=scope.get("client") or ("",0)
            if client[0] not in ("127.0.0.1","::1","testclient"):
                return await self.respond(send,403,{"ok":False})
            return await self.respond(send,200,{"ok":True,"version":VERSION,
                "service":self.service,"pid":os.getpid(),"draining":holding(self.service,self.root)})
        # Real health routes remain usable while held. No business API bypass.
        if path in ("/health","/api/health","/openapi.json"):
            return await self.app(scope,receive,send)
        with admission(self.service,root=self.root) as allowed:
            if not allowed:
                return await self.respond(send,503,{"ok":False,"status":"release_draining",
                    "detail":"服务正在平滑发布，请稍后刷新；本次请求未执行"})
            return await self.app(scope,receive,send)
    @staticmethod
    async def respond(send,status,data):
        body=json.dumps(data,ensure_ascii=False).encode()
        await send({"type":"http.response.start","status":status,
            "headers":[(b"content-type",b"application/json; charset=utf-8"),
                       (b"cache-control",b"no-store"),(b"retry-after",b"10")]})
        await send({"type":"http.response.body","body":body})
