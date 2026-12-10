"""Cooperative release barrier: new units refuse admission, admitted units finish.
Separate from business automation and transport authority. Never edits queues.
POSIX flock is kernel-owned, so process death cannot leave a fake active lease.

Two-stage drain:
- Background workers (`bg_admission` / `run` / `bg_holding`) use `{service}.bg.hold`
  and `{service}.bg.lock`. Draining background work FIRST lets in-flight AI/research
  units finish while the HTTP UI stays 100% online.
- HTTP admission (`BarrierASGI` / `admission` / `holding`) uses `{service}.hold`
  and `{service}.lock`, held only for the brief (~5-10s) restart window.
- Orphaned pre-restart draining markers left by a SIGKILL'd controller (verified via
  non-blocking `controller.lock` + matching `state.json` `request_id` and pre-restart
  phase) are cleared automatically so deadlocks cannot persist.
"""
from __future__ import annotations
import contextlib
import datetime
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time

VERSION = 1
ROOT = Path(__file__).resolve().parents[1]/"runtime"/"release_drain"
SERVICES = ("crm", "hub")
_PRE_RESTART_DRAIN_PHASES = frozenset(("draining", "draining_background"))
_REQ_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_LOGGER = logging.getLogger("crm.release_drain")

_ACTIVE_BG_LOCK = threading.Lock()
_ACTIVE_BG_UNITS: dict[int, tuple[str, str, float]] = {}
_ACTIVE_BG_SEQ = 0
_TLS = threading.local()

_STALE_CHECK_LOCK = threading.Lock()
_STALE_CHECK_AT: dict[str, float] = {}


def paths(service, root=None):
    if service not in SERVICES: raise ValueError("unknown release service")
    root=Path(root or ROOT)
    return root/(service+".hold"),root/(service+".lock")


def bg_paths(service, root=None):
    if service not in SERVICES: raise ValueError("unknown release service")
    root=Path(root or ROOT)
    return root/(service+".bg.hold"),root/(service+".bg.lock")


def isolated_test():
    return str(os.environ.get("CRM_TEST_MODE") or "").lower() in {"1","true","yes","on"} or any("unittest" in x.lower() or "pytest" in x.lower() or Path(x).name.startswith("test_") for x in sys.argv)


def _read_marker_id(path: Path) -> str:
    try:
        if path.is_symlink() or not path.exists():
            return ""
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def clear_orphaned_draining_holds(root=None, *, controller_locked: bool = False) -> list[str]:
    """Clear orphaned pre-restart draining holds when the controller process is dead.

    Safety invariants:
    - Never touches holds created manually or with non-UUID content (e.g. 'prior').
    - Never touches holds when `state.json` is in `applying_source`, `restarting`,
      `failed_held`, or any post-mutation phase.
    - Never touches holds while `controller.lock` is held by a live controller.
    """
    base = Path(root or ROOT)
    state_file = base / "state.json"
    if not state_file.is_file() or state_file.is_symlink():
        return []
    lock_fd = None
    if not controller_locked:
        try:
            lock_fd = open_lock(base / "controller.lock")
        except OSError:
            return []
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            return []
    try:
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(state, dict):
            return []
        phase = str(state.get("phase") or "")
        req_id = str(state.get("request_id") or "").strip()
        if phase not in _PRE_RESTART_DRAIN_PHASES or not _REQ_ID_RE.fullmatch(req_id):
            return []
        cleared: list[str] = []
        for svc in SERVICES:
            for label, marker in ((svc, paths(svc, base)[0]), (f"{svc}.bg", bg_paths(svc, base)[0])):
                if _read_marker_id(marker) == req_id:
                    try:
                        marker.unlink()
                        cleared.append(label)
                    except FileNotFoundError:
                        pass
        if cleared:
            updated = dict(state)
            updated.update(
                phase="auto_recovered_dead_controller",
                previous_phase=phase,
                cleared_holds=cleared,
                updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            )
            try:
                tmp = base / "state.tmp"
                tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
                os.chmod(tmp, 0o600)
                tmp.replace(state_file)
                with (base / "history.jsonl").open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(updated, ensure_ascii=False) + "\n")
            except OSError as exc:
                _LOGGER.warning("failed to record stale drain auto-recovery: %s", exc)
            _LOGGER.warning("cleared orphaned pre-restart drain holds %s (dead controller req=%s)", cleared, req_id)
        return cleared
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def _maybe_clear_orphaned(root) -> None:
    key = str(Path(root or ROOT))
    now_m = time.monotonic()
    with _STALE_CHECK_LOCK:
        last = _STALE_CHECK_AT.get(key, 0.0)
        if (now_m - last) < 2.0:
            return
        _STALE_CHECK_AT[key] = now_m
    clear_orphaned_draining_holds(root, controller_locked=False)


def holding(service, root=None):
    if root is None and isolated_test(): return False
    # Threads running inside a background unit (`DRAIN.run` / `bg_admission`)
    # cooperate with Stage 1 background drain automatically when they poll `holding()`.
    if root is None and getattr(_TLS, "bg_depth", 0) > 0:
        return bg_holding(service, root)
    marker,_=paths(service,root)
    if not (marker.exists() or marker.is_symlink()):
        return False
    if not marker.is_symlink():
        _maybe_clear_orphaned(root)
    return marker.exists() or marker.is_symlink()


def bg_holding(service, root=None):
    """True when either background-drain or full HTTP-drain hold is active."""
    if root is None and isolated_test(): return False
    bg_marker,_=bg_paths(service,root)
    marker,_=paths(service,root)
    exists = bg_marker.exists() or bg_marker.is_symlink() or marker.exists() or marker.is_symlink()
    if not exists:
        return False
    if not bg_marker.is_symlink() and not marker.is_symlink():
        _maybe_clear_orphaned(root)
    return bg_marker.exists() or bg_marker.is_symlink() or marker.exists() or marker.is_symlink()


def active_background_units(service=None) -> list[dict]:
    now_m = time.monotonic()
    with _ACTIVE_BG_LOCK:
        items = [
            {"service": svc, "unit": name, "elapsed_s": round(max(0.0, now_m - started), 1)}
            for svc, name, started in _ACTIVE_BG_UNITS.values()
            if service is None or svc == service
        ]
    items.sort(key=lambda x: -x["elapsed_s"])
    return items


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


@contextlib.contextmanager
def bg_admission(service, *, root=None, label=None):
    """Shared lock for background workers, isolated from HTTP admission."""
    global _ACTIVE_BG_SEQ
    if root is None and isolated_test():
        yield True
        return
    _,lock=bg_paths(service,root)
    if bg_holding(service,root):
        yield False
        return
    fd=open_lock(lock)
    token = None
    try:
        try: fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        allowed = not bg_holding(service,root)
        if allowed:
            with _ACTIVE_BG_LOCK:
                _ACTIVE_BG_SEQ += 1
                token = _ACTIVE_BG_SEQ
                _ACTIVE_BG_UNITS[token] = (service, str(label or "worker"), time.monotonic())
            _TLS.bg_depth = getattr(_TLS, "bg_depth", 0) + 1
        try:
            yield allowed
        finally:
            if allowed:
                _TLS.bg_depth = max(0, getattr(_TLS, "bg_depth", 1) - 1)
    finally:
        if token is not None:
            with _ACTIVE_BG_LOCK:
                _ACTIVE_BG_UNITS.pop(token, None)
        os.close(fd)


def run(service, fn, *args, **kwargs):
    unit_name = f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', getattr(fn, '__name__', 'fn'))}".strip(".")
    with bg_admission(service, label=unit_name) as allowed:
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
        path=scope.get("path") or ""
        if path=="/__release_drain_health":
            client=scope.get("client") or ("",0)
            if client[0] not in ("127.0.0.1","::1","testclient"):
                return await self.respond(send,403,{"ok":False})
            return await self.respond(send,200,{
                "ok":True,"version":VERSION,"service":self.service,"pid":os.getpid(),
                "draining":holding(self.service,self.root),
                "bg_draining":bg_holding(self.service,self.root),
                "bg_drain_supported":True,
                "active_background_units":active_background_units(self.service),
            })
        # Real health routes remain usable while held. No business API bypass.
        if path in ("/health","/api/health","/openapi.json"):
            return await self.app(scope,receive,send)
        with admission(self.service,root=self.root) as allowed:
            if not allowed:
                if self._wants_html(scope, path):
                    return await self.respond_html_draining(send)
                return await self.respond(send,503,{"ok":False,"status":"release_draining",
                    "detail":"服务正在平滑发布，请稍后刷新；本次请求未执行"})
            return await self.app(scope,receive,send)
    @staticmethod
    def _wants_html(scope, path: str) -> bool:
        if scope.get("method") != "GET" or path.startswith("/api/"):
            return False
        for k, v in scope.get("headers") or ():
            if k.lower() == b"accept":
                return b"text/html" in v.lower()
        return False
    @staticmethod
    async def respond_html_draining(send):
        html = (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta http-equiv='refresh' content='3'><title>服务正在重启…</title>"
            "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;display:flex;"
            "align-items:center;justify-content:center;min-height:100vh;margin:0;background:#f8fafc;color:#1e293b}"
            ".box{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:28px 32px;max-width:420px;text-align:center;"
            "box-shadow:0 4px 16px rgba(15,23,42,.06)}h2{margin:0 0 8px;font-size:18px}p{margin:0;color:#64748b;font-size:14px}</style>"
            "</head><body><div class='box'><h2>服务正在平滑重启</h2>"
            "<p>通常只需 5–10 秒，页面将每 3 秒自动刷新，无需手动操作。</p></div></body></html>"
        ).encode("utf-8")
        await send({"type":"http.response.start","status":503,
            "headers":[(b"content-type",b"text/html; charset=utf-8"),
                       (b"cache-control",b"no-store"),(b"retry-after",b"3")]})
        await send({"type":"http.response.body","body":html})
    @staticmethod
    async def respond(send,status,data):
        body=json.dumps(data,ensure_ascii=False).encode()
        await send({"type":"http.response.start","status":status,
            "headers":[(b"content-type",b"application/json; charset=utf-8"),
                       (b"cache-control",b"no-store"),(b"retry-after",b"10")]})
        await send({"type":"http.response.body","body":body})
