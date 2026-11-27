"""HTTP client for the local WhatsApp Message Scheduler bridge."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("WA_SCHEDULER_URL", "http://127.0.0.1:41739").rstrip("/")
TOKEN = os.environ.get(
    "WA_SCHEDULER_TOKEN",
    "28d883d8da1b19f304308f5a5e9c0231b7e10541f9a0a39e",
)


class WhatsAppSchedulerError(RuntimeError):
    pass


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _urlopen(req, *, timeout: float = 5):
    host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    if host in _LOCAL_HOSTS:
        # Local Bridge traffic must never inherit macOS/VPN HTTP(S) proxy settings.
        # A proxy can turn http://127.0.0.1:41739 into an unrelated Cloudflare 400.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _request(method: str, path: str, body: dict | None = None, *, auth: bool = True) -> dict:
    import company_runtime_scope as SCOPE
    # M6 P0: do not allow new multi-user outbound to inherit Alex's single
    # WA bridge. Keep history reads and safe cancellation independently
    # operable while account-specific WA transport is commissioned.
    if (SCOPE.active_company() == "LANJING"
            and os.environ.get("CRM_MULTI_USER_AUTH") == "1"
            and method.upper() == "POST"
            and (path == "/v1/tasks" or path.endswith("/retry")
                 or path.endswith("/reschedule"))):
        raise WhatsAppSchedulerError(
            "多员工模式禁止通过旧单号码 WA 桥接外发；必须走对应员工已验证号码"
        )
    if SCOPE.active_company() == "LANJING":
        # This boundary covers direct workers and history/phone lookup jobs too,
        # not only the HTTP dispatch endpoints. Never touch the retired bridge.
        if not SCOPE.whatsapp_transport_ready():
            raise WhatsAppSchedulerError("澜晶 WhatsApp 独立桥接尚未验收；旧洛可桥接禁止访问")
        if BASE_URL != str(os.environ.get("WA_SCHEDULER_URL") or "").rstrip("/"):
            raise WhatsAppSchedulerError("WhatsApp 桥接地址与当前澜晶配置不一致")
        probe = urllib.request.Request(BASE_URL + "/health", method="GET")
        try:
            with _urlopen(probe, timeout=5) as response:
                identity = json.load(response)
        except (OSError, ValueError) as exc:
            raise WhatsAppSchedulerError("澜晶 WhatsApp 桥接身份无法验证") from exc
        phone = lambda value: "".join(c for c in str(value or "") if c.isdigit())
        if (identity.get("company_id") != "LANJING" or identity.get("queue_id") != "LANJING"
                or phone(identity.get("account_phone")) != phone(os.environ.get("WA_SCHEDULER_ACCOUNT_PHONE"))):
            raise WhatsAppSchedulerError("WhatsApp 登录身份或独立队列不是已验收的澜晶配置")
    raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(BASE_URL + path, data=raw, method=method, headers=headers)
    try:
        with _urlopen(req, timeout=5) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            raw_error = exc.read()
        except Exception:
            raw_error = b""
        error_text = raw_error.decode("utf-8", errors="replace").strip() if raw_error else ""
        try:
            detail = json.loads(error_text) if error_text else {}
        except Exception:
            detail = {}
        message = str(detail.get("error") or detail.get("detail") or error_text or f"WhatsApp scheduler HTTP {exc.code}").strip()
        code = str(detail.get("code") or "").strip()
        if code and code not in message:
            message = f"{message} [{code}]"
        raise WhatsAppSchedulerError(f"{message} (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        raise WhatsAppSchedulerError(f"WhatsApp scheduler bridge unavailable: {exc}") from exc


def health() -> dict:
    return _request("GET", "/health", auth=False)


def create_task(*, external_id: str, request_hash: str, recipient_name: str,
                phone_e164: str, message: str, scheduled_at_ms: int,
                mode: str = "auto_send") -> dict:
    return _request("POST", "/v1/tasks", {
        "externalId": external_id,
        "requestHash": request_hash,
        "target": {"chatTitle": recipient_name, "phoneE164": phone_e164},
        "message": message,
        "scheduledAt": scheduled_at_ms,
        "mode": mode,
    })


def task_by_external(external_id: str) -> dict:
    return _request("GET", "/v1/tasks/by-external/" + urllib.parse.quote(external_id, safe=""))


def retry_task(*, bridge_task_id: str, request_hash: str, scheduled_at_ms: int) -> dict:
    return _request("POST", f"/v1/tasks/{urllib.parse.quote(bridge_task_id, safe='')}/retry", {
        "requestHash": request_hash,
        "scheduledAt": scheduled_at_ms,
    })


def cancel_task(*, bridge_task_id: str, request_hash: str | None = None,
                reason: str = "CRM context invalidated") -> dict:
    return _request("POST", f"/v1/tasks/{urllib.parse.quote(bridge_task_id, safe='')}/cancel", {
        "requestHash": request_hash,
        "reason": reason,
    })


def create_history_job(*, phone_e164: str, chat_title: str | None = None,
                       limit: int = 50, max_scrolls: int = 4) -> dict:
    return _request("POST", "/v1/history/jobs", {
        "phoneE164": phone_e164, "chatTitle": chat_title,
        "limit": limit, "maxScrolls": max_scrolls,
    })


def history_job(job_id: str) -> dict:
    return _request("GET", "/v1/history/jobs/" + urllib.parse.quote(job_id, safe=""))


def history_messages(phone_e164: str, limit: int = 50) -> dict:
    phone = "".join(ch for ch in phone_e164 if ch.isdigit())
    return _request("GET", "/v1/history/messages/" + urllib.parse.quote(phone, safe="") + f"?limit={int(limit)}")


def create_phone_lookup(phone_e164: str) -> dict:
    return _request("POST", "/v1/wa/check-number", {"phoneE164": phone_e164})


def phone_lookup(job_id: str) -> dict:
    return _request("GET", "/v1/wa/check-number/" + urllib.parse.quote(job_id, safe=""))
