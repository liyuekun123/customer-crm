"""One-way provisioning of opaque routes before a tracked draft is approved.

This is a service transport, not an employee API. The Worker does not receive
customer names, email addresses, contact IDs or SMTP credentials.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request


class EdgePublishError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise EdgePublishError("Tracking edge unexpectedly redirected")


def _post(path: str, payload: dict) -> dict:
    secret = os.environ.get("CRM_ENGAGEMENT_EDGE_PUBLISH_SECRET", "")
    if len(secret) < 32:
        raise EdgePublishError("Tracking edge publishing secret is not configured")
    if path not in {"/admin/routes", "/admin/revoke"}:
        raise EdgePublishError("Unknown edge publish operation")
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
    if len(raw) > 32768:
        raise EdgePublishError("Too many tracking links")
    when = str(int(time.time()))
    digest = hmac.new(secret.encode(), when.encode()+b"."+raw,
                      hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        "https://track.lanjingchemical.com"+path, data=raw, method="POST",
        headers={"Content-Type": "application/json",
                 # Cloudflare BIC rejects Python-urllib's generic UA with
                 # 1010; identify our signed service honestly.
                 "User-Agent": "LanjingCRM-EngagementPublisher/1.0",
                 "X-Engagement-Timestamp": when,
                 "X-Engagement-Signature": digest},
    )
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=5) as resp:
            result = json.loads(resp.read(1024))
    except urllib.error.HTTPError as exc:
        # Record a status, never disclose the signed payload or tokens.
        raise EdgePublishError(
            "Tracking edge rejected signed publish (HTTP "+str(exc.code)+")") from exc
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise EdgePublishError("Tracking edge publication failed") from exc
    if result.get("ok") is not True:
        raise EdgePublishError("Tracking edge did not acknowledge routing")
    return result


def publish(routes: list[dict]) -> None:
    result = _post("/admin/routes", {"routes": routes})
    if result.get("published") != len(routes):
        raise EdgePublishError("Tracking edge did not confirm every link")


def revoke(tokens: list[str]) -> None:
    result = _post("/admin/revoke", {"tokens": tokens})
    if result.get("revoked") != len(tokens):
        raise EdgePublishError("Tracking edge revocation not confirmed")


def sync_status() -> dict:
    """Read cloud backlog statistics, never routes or tracking tokens."""
    secret = os.environ.get("CRM_ENGAGEMENT_EDGE_PUBLISH_SECRET", "")
    if len(secret) < 32:
        raise EdgePublishError("Tracking edge status secret is not configured")
    when = str(int(time.time()))
    signature = hmac.new(secret.encode(), (when+".").encode(),
                         hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        "https://track.lanjingchemical.com/admin/sync-status", method="GET",
        headers={"User-Agent":"LanjingCRM-EngagementPublisher/1.0",
                 "X-Engagement-Timestamp":when,
                 "X-Engagement-Signature":signature})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=6) as resp:
            result = json.loads(resp.read(4096))
    except urllib.error.HTTPError as exc:
        raise EdgePublishError("Tracking status unavailable (HTTP "+str(exc.code)+")") from exc
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise EdgePublishError("Tracking edge status unavailable") from exc
    if result.get("ok") is not True or not isinstance(result.get("counts"), dict):
        raise EdgePublishError("Invalid tracking edge status")
    return {"counts":result["counts"],
            "health":result.get("health") if isinstance(result.get("health"),dict) else {},
            "oldest_pending_utc":result.get("oldest_pending_utc"),
            "last_synced_utc":result.get("last_synced_utc")}
