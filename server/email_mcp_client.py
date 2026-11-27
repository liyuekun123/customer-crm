"""Small CRM-side client for the loopback luoke-email HTTP bridge.

Production uses HTTP to preserve the service boundary. Tests may opt into EMAIL_MCP_MODE=fake
only together with EMAIL_MCP_ALLOW_FAKE=1, so an accidental fake setting cannot silently replace real delivery.
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.parse
from pathlib import Path
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx


BASE_URL = os.environ.get("EMAIL_MCP_HTTP_URL", "http://127.0.0.1:4191").rstrip("/")
MODE = os.environ.get("EMAIL_MCP_MODE", "http").strip().lower()
ALLOW_FAKE = os.environ.get("EMAIL_MCP_ALLOW_FAKE", "").strip() == "1"
TIMEOUT = float(os.environ.get("EMAIL_MCP_TIMEOUT", "30"))

# Legacy HTTP entrypoints must obey the same on-disk STOP marker as launchd.
STEP5_TRANSITION_HOLD = Path(__file__).resolve().parents[1] / 'runtime/step5_transition_hold.active'

_FAKE_JOBS: dict[str, dict[str, Any]] = {}
_FAKE_SEND_RESULT: dict[str, Any] | None = None
_FAKE_TIMEOUT_AFTER_STORE: dict[str, dict[str, Any]] = {}
_FAKE_BOUNCE_RECORDS: list[dict[str, Any]] = []
_FAKE_REPLY_RECORDS: list[dict[str, Any]] = []


class EmailMCPError(RuntimeError):
    pass


def _fake_id(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "fake-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _fake_message_id(payload: dict[str, Any]) -> str:
    return f"<{_fake_id(payload)}@luokechem.test>"


def _fake_find(ref: str) -> dict[str, Any] | None:
    if ref in _FAKE_JOBS:
        return _FAKE_JOBS[ref]
    return next((x for x in _FAKE_JOBS.values() if x.get("external_id") == ref), None)


def _fake_public(item: dict[str, Any], *, replay: bool = False) -> dict[str, Any]:
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    if replay:
        out["idempotent_replay"] = True
    return out


def _fake_store(payload: dict[str, Any], result: dict[str, Any], *, mode: str) -> dict[str, Any]:
    external_id = str(payload.get("external_id") or "")
    request_hash = str(payload.get("request_hash") or "") or _fake_id({"mode": mode, **payload})
    existing = _fake_find(external_id) if external_id else None
    if existing:
        if existing.get("mode") != mode or existing.get("request_hash") != request_hash:
            raise EmailMCPError(f"Email MCP rejected request: external_id {external_id!r} 已绑定到不同的邮件请求")
        return existing
    mid = _fake_id({"external_id": external_id, "mode": mode})
    item = {
        "ok": result.get("ok", True), "msgid": mid, "external_id": external_id or None,
        "mode": mode, "request_hash": request_hash,
        "to_addr": payload.get("to"), "subject": payload.get("subject"),
        "send_at_beijing": payload.get("send_at_beijing"),
        "status": result.get("status"), "error": result.get("error"),
        "smtp_message_id": result.get("smtp_message_id"), "sent_at": result.get("sent_at"),
        "smtp_status": result.get("smtp_status"), "archive_status": result.get("archive_status"),
        "test_mode": True,
    }
    _FAKE_JOBS[mid] = item
    return item


def _now_bj() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


def _request(method: str, path: str, payload: dict[str, Any] | None = None,
             *, allow_statuses: set[str] | None = None) -> dict[str, Any]:
    import company_runtime_scope as SCOPE
    lanjing = SCOPE.active_company() == "LANJING"
    if lanjing and (os.environ.get('CRM_4192_RETIRED') == '1'
                    or STEP5_TRANSITION_HOLD.exists()
                    or STEP5_TRANSITION_HOLD.is_symlink()):
        raise EmailMCPError(
            "旧版单邮箱服务已停用；请在 CRM 使用本人已绑定的 4193 邮箱审核与排程。"
            "旧邮件若尚未绑定个人邮箱，须先修正发件邮箱并重新审批，不得回退旧通道")
    # M6 P0: the legacy one-mailbox bridge MUST NOT send for new multi-user
    # sessions. Account-bound transport dispatch is a separate audited path.
    # This flag stays off in Alex production until all workers and queues
    # are migrated; cancellation and read-only reconciliation remain allowed.
    if (lanjing and os.environ.get("CRM_MULTI_USER_AUTH") == "1"
            and method.upper() == "POST" and path.startswith("/email/")
            and path != "/email/cancel"):
        raise EmailMCPError(
            "多员工模式禁止通过旧 Alex 单邮箱 MCP 发信；必须走已核验员工邮箱账号路由"
        )
    if lanjing:
        endpoint = urllib.parse.urlparse(BASE_URL)
        if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}
                or endpoint.port != 4192 or endpoint.username or endpoint.password
                or os.environ.get("CRM_MAILBOX_ID") != "alex@lanjingchemical.com"):
            raise EmailMCPError(
                "当前请求进入了旧单邮箱接口，但发件邮箱配置与旧接口不匹配。"
                "请刷新 CRM 并使用本人已绑定的 4193 邮箱流程，切勿切回 4192")

    def check_identity(data):
        if data.get("company_id") != "LANJING" or data.get("mailbox_id") != "alex@lanjingchemical.com":
            raise EmailMCPError("邮箱服务身份不是澜晶已配置的独立邮箱")

    try:
        # Email MCP is a loopback-only service. Never inherit macOS/VPN proxy
        # settings for 127.0.0.1; otherwise a VPN/system HTTP proxy can turn a
        # local bridge request into an unrelated non-JSON 400 response.
        with httpx.Client(timeout=TIMEOUT, trust_env=False) as client:
            if lanjing and path != "/health":
                probe = client.request("GET", BASE_URL + "/health")
                try:
                    identity = probe.json()
                except ValueError as exc:
                    raise EmailMCPError("澜晶邮箱服务身份无法验证") from exc
                check_identity(identity)
                if probe.status_code >= 400 or not identity.get("ok"):
                    raise EmailMCPError("澜晶邮箱服务尚未就绪")
                if path.startswith("/email/") and identity.get("read_only"):
                    raise EmailMCPError("澜晶邮箱当前仅允许只读验收，发送与队列操作保持锁定")
            r = client.request(method, BASE_URL + path, json=payload)
    except httpx.HTTPError as e:
        raise EmailMCPError(f"Email MCP bridge unavailable: {e}") from e

    try:
        data = r.json()
    except Exception as e:
        raise EmailMCPError(f"Email MCP bridge returned non-JSON response ({r.status_code})") from e
    if lanjing and path == "/health":
        check_identity(data)

    allowed = allow_statuses or set()
    if data.get("status") in allowed:
        return data
    if r.status_code >= 400 or not data.get("ok"):
        detail = data.get("error") or data.get("status") or f"HTTP {r.status_code}"
        raise EmailMCPError(f"Email MCP rejected request: {detail}")
    return data


def _ensure_fake_allowed() -> None:
    if not ALLOW_FAKE:
        raise EmailMCPError("EMAIL_MCP_MODE=fake requires EMAIL_MCP_ALLOW_FAKE=1 (tests only)")


def health() -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        return {"ok": True, "service": "luoke-email-fake"}
    if MODE != "http":
        raise EmailMCPError(f"Unsupported EMAIL_MCP_MODE={MODE!r}")
    return _request("GET", "/health")


def imap_readiness(*, folder: str = "INBOX") -> dict[str, Any]:
    """Live, read-only IMAP readiness probe used after system resume."""
    if MODE == "fake":
        _ensure_fake_allowed()
        return {
            "ok": True,
            "status": "ready",
            "folder": folder,
            "test_mode": True,
        }
    return _request("POST", "/imap/readiness", {"folder": folder})


def send_now(payload: dict[str, Any]) -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        external_id = str(payload.get("external_id") or "")
        existing = _fake_find(external_id) if external_id else None
        if existing:
            try:
                current = _fake_store(payload, {}, mode="immediate")
            except EmailMCPError as e:
                return {
                    "ok": False, "status": "idempotency_conflict",
                    "external_id": external_id, "error": str(e), "test_mode": True,
                }
            return _fake_public(current, replay=True)
        result = dict(_FAKE_SEND_RESULT) if _FAKE_SEND_RESULT is not None else {
            "ok": True, "status": "sent",
            "smtp_message_id": _fake_message_id(payload), "sent_at": _now_bj(),
            "smtp_status": "sent", "archive_status": "archived", "remaining_quota": 299,
        }
        item = _fake_store(payload, result, mode="immediate")
        if external_id in _FAKE_TIMEOUT_AFTER_STORE:
            override = _FAKE_TIMEOUT_AFTER_STORE.pop(external_id)
            item.update(override)
            raise EmailMCPError("Email MCP bridge unavailable: simulated timeout after request was accepted")
        return {**_fake_public(item), **({"remaining_quota": result["remaining_quota"]} if "remaining_quota" in result else {}), "idempotent_replay": False}
    return _request("POST", "/email/send", payload,
                    allow_statuses={"failed", "sent_archive_failed", "idempotency_conflict"})


def schedule(payload: dict[str, Any]) -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        external_id = str(payload.get("external_id") or "")
        existing = _fake_find(external_id) if external_id else None
        if existing:
            try:
                item = _fake_store(payload, {}, mode="scheduled")
            except EmailMCPError as e:
                return {
                    "ok": False, "status": "idempotency_conflict",
                    "external_id": external_id, "error": str(e), "test_mode": True,
                }
            out = _fake_public(item, replay=True)
            if out.get("status") == "pending":
                out["status"] = "scheduled"
            return out
        item = _fake_store(payload, {
            "ok": True, "status": "pending", "error": None,
            "smtp_message_id": None, "sent_at": None,
            "smtp_status": None, "archive_status": None,
        }, mode="scheduled")
        return {
            "ok": True, "status": "scheduled", "msgid": item["msgid"],
            "external_id": item.get("external_id"), "idempotent_replay": False, "test_mode": True,
        }
    return _request("POST", "/email/schedule", payload,
                    allow_statuses={"failed", "idempotency_conflict"})


def job(ref: str) -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        item = _fake_find(ref)
        if not item:
            return {"ok": False, "status": "not_found", "ref": ref, "error": "job not found", "test_mode": True}
        return _fake_public(item)
    return _request("GET", f"/email/jobs/{ref}", allow_statuses={"failed", "not_found"})


def cancel(msgid: str) -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        item = _fake_find(msgid)
        if item and item.get("status") in {"pending", "scheduled"}:
            item.update({"status": "cancelled", "error": None, "ok": False})
        return {"ok": True, "status": "cancelled", "msgid": msgid, "test_mode": True}
    return _request("POST", "/email/cancel", {"msgid": msgid})


def imap_bootstrap(*, folder: str = "INBOX", lookback: int = 20) -> dict[str, Any]:
    lookback = max(1, min(int(lookback or 20), 200))
    if MODE == "fake":
        _ensure_fake_allowed()
        uids = sorted({
            int(x["uid"])
            for x in [*_FAKE_REPLY_RECORDS, *_FAKE_BOUNCE_RECORDS]
            if str(x.get("uid") or "").isdigit()
        })
        recent = [str(x) for x in uids[-lookback:]]
        first = int(recent[0]) if recent else None
        return {
            "ok": True, "status": "bootstrap", "folder": folder or "INBOX",
            "uidvalidity": "fake-reply-uidvalidity-1",
            "uidnext": str((uids[-1] + 1) if uids else 1),
            "recent_uids": recent,
            "after_uid": max(0, first - 1) if first is not None else 0,
            "test_mode": True,
        }
    return _request("POST", "/imap/bootstrap", {
        "folder": folder, "lookback": lookback,
    })


def history_search(
    *, folder: str = "INBOX", criterion: str = "ALL", limit: int = 50,
) -> dict[str, Any]:
    """Read-only structured historical mailbox search.

    The HTTP bridge returns headers only; no message body crosses into CRM.
    """
    limit = max(1, min(int(limit or 50), 100))
    if MODE == "fake":
        _ensure_fake_allowed()
        return {
            "ok": True,
            "status": "history_search",
            "folder": folder,
            "criterion": criterion,
            "total_matches": 0,
            "returned": 0,
            "truncated": False,
            "items": [],
            "test_mode": True,
        }
    return _request("POST", "/imap/history-search", {
        "folder": folder,
        "criterion": criterion,
        "limit": limit,
    })


def reply_scan(*, folder: str = "INBOX", after_uid: int = 0, limit: int = 100) -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        after_uid = max(0, int(after_uid or 0))
        limit = max(1, min(int(limit or 100), 500))
        records = sorted(
            [dict(x) for x in _FAKE_REPLY_RECORDS
             if str(x.get("uid") or "").isdigit() and int(x["uid"]) > after_uid],
            key=lambda x: int(x["uid"]),
        )[:limit]
        return {
            "ok": True, "status": "scanned", "folder": folder or "INBOX",
            "uidvalidity": "fake-reply-uidvalidity-1", "uidnext": None,
            "after_uid": after_uid, "records": records, "scanned": len(records),
            "reply_messages": sum(1 for x in records if x.get("kind") == "reply"),
            "auto_reply_messages": sum(1 for x in records if x.get("kind") == "auto_reply"),
            "bounce_messages": sum(1 for x in records if x.get("kind") == "bounce"),
            "errors": sum(1 for x in records if x.get("kind") == "error"),
            "test_mode": True,
        }
    return _request("POST", "/imap/replies", {
        "folder": folder, "after_uid": int(after_uid or 0), "limit": int(limit or 100),
    })


def bounce_scan(*, folder: str = "INBOX", after_uid: int = 0, limit: int = 100) -> dict[str, Any]:
    if MODE == "fake":
        _ensure_fake_allowed()
        after_uid = max(0, int(after_uid or 0))
        limit = max(1, min(int(limit or 100), 500))
        records = sorted(
            [dict(x) for x in _FAKE_BOUNCE_RECORDS
             if str(x.get("uid") or "").isdigit() and int(x["uid"]) > after_uid],
            key=lambda x: int(x["uid"]),
        )[:limit]
        return {
            "ok": True, "status": "scanned", "folder": folder or "INBOX",
            "uidvalidity": "fake-uidvalidity-1", "uidnext": None,
            "after_uid": after_uid, "records": records, "scanned": len(records),
            "bounce_messages": sum(1 for x in records if x.get("kind") == "bounce"),
            "errors": sum(1 for x in records if x.get("kind") == "error"),
            "test_mode": True,
        }
    return _request("POST", "/imap/bounces", {
        "folder": folder, "after_uid": int(after_uid or 0), "limit": int(limit or 100),
    })


def set_fake_send_result_for_test(result: dict[str, Any] | None) -> None:
    """Test-only hook; fake mode remains protected by the explicit second gate."""
    _ensure_fake_allowed()
    global _FAKE_SEND_RESULT
    _FAKE_SEND_RESULT = dict(result) if result is not None else None


def set_fake_job_result_for_test(ref: str, result: dict[str, Any]) -> None:
    """Test-only hook for durable-job result synchronization."""
    _ensure_fake_allowed()
    item = _fake_find(ref)
    if not item:
        raise EmailMCPError(f"fake job not found: {ref}")
    item.update(dict(result))


def set_fake_timeout_after_store_for_test(external_id: str, result: dict[str, Any]) -> None:
    """Simulate: Email service accepted/persisted the request, but CRM saw an HTTP timeout."""
    _ensure_fake_allowed()
    _FAKE_TIMEOUT_AFTER_STORE[str(external_id)] = dict(result)


def set_fake_reply_records_for_test(records: list[dict[str, Any]]) -> None:
    """Replace the fake ordinary-inbound stream; never touches a real mailbox."""
    _ensure_fake_allowed()
    _FAKE_REPLY_RECORDS[:] = [dict(x) for x in records]


def set_fake_bounce_records_for_test(records: list[dict[str, Any]]) -> None:
    """Replace the fake IMAP scan stream; never touches a real mailbox."""
    _ensure_fake_allowed()
    _FAKE_BOUNCE_RECORDS[:] = [dict(x) for x in records]
