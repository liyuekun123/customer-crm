"""Pull active-company website inquiries into the original CRM without public ingress.

The website remains the public write boundary (Pboot message form). This worker runs inside
CRM and reads only new Pboot message rows over the existing SSH deployment channel.

Safety invariants:
- first successful run bootstraps to the current remote max id; historical messages are not imported
- cursor advances only after each row is durably audited in website_inbound
- valid inquiries are idempotently merged by existing customer/contact/event helpers
- malformed rows become needs_review + a persistent notification and do not block later rows
- valid inquiries enter the existing reply_review + AI analysis pipeline; any outbound stays approval-gated
"""
from __future__ import annotations

import json
import re
import os
import shlex
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from db import IdGen, get_conn, now_str
from importers import common as C
import notification_service as NS
import inbound_reply_task_service as IRT
import reply_draft_context_guard as RDG


_ACTIVE_COMPANY = os.environ.get("CRM_ACTIVE_COMPANY", "LUOKE").strip().upper()
_IS_LANJING = _ACTIVE_COMPANY == "LANJING"
_SITE_DOMAIN = "lanjingchemical.com" if _IS_LANJING else "luokechem.com"
_SITE_MAILBOX = "info@lanjingchemical.com" if _IS_LANJING else "info@luokechem.com"
_REMOTE_CONFIG_FILE = "config/database.php" if _IS_LANJING else "config/database_mysql.php"
_SNAPSHOT_UIDVALIDITY = "lanjingchemical-v1" if _IS_LANJING else "luokechem-v1"
_SCOPE = "website_inquiry:" + _SITE_DOMAIN
_ENABLED = os.environ.get("WEBSITE_INQUIRY_SYNC_ENABLED", "0").strip().lower() in {
    "1", "true", "yes", "on"
}
_INTERVAL = max(60.0, float(os.environ.get("WEBSITE_INQUIRY_SYNC_INTERVAL", "600")))
_LIMIT = max(1, min(int(os.environ.get("WEBSITE_INQUIRY_SYNC_LIMIT", "20")), 100))
_TIMEOUT = max(10.0, float(os.environ.get("WEBSITE_INQUIRY_SSH_TIMEOUT", "45")))
_DEFAULT_DEPLOY_ENV = str(
    (Path(__file__).resolve().parents[2]
     / ("lanjing-website" if _IS_LANJING else "luoke")
     / ".deploy.env").resolve()
)
_DEPLOY_ENV = os.environ.get("WEBSITE_INQUIRY_DEPLOY_ENV", _DEFAULT_DEPLOY_ENV).strip()

_stop = threading.Event()
_thread: threading.Thread | None = None
_sync_lock = threading.Lock()


class WebsiteInquirySyncError(RuntimeError):
    pass


def _ensure_state(conn) -> dict[str, Any]:
    conn.execute(
        """INSERT INTO website_inquiry_sync_state
           (scope,last_remote_id,bootstrap_completed,last_sync_at,last_error,updated_at)
           VALUES (?,0,0,NULL,NULL,?)
           ON CONFLICT(scope) DO NOTHING""",
        (_SCOPE, now_str()),
    )
    return dict(
        conn.execute(
            "SELECT * FROM website_inquiry_sync_state WHERE scope=?", (_SCOPE,)
        ).fetchone()
    )


def _set_state(
    conn,
    *,
    last_remote_id: int | None = None,
    bootstrap_completed: bool | None = None,
    last_error: str | None = None,
    synced: bool = False,
) -> None:
    state = _ensure_state(conn)
    cursor = (
        int(state.get("last_remote_id") or 0)
        if last_remote_id is None
        else int(last_remote_id)
    )
    boot = (
        int(state.get("bootstrap_completed") or 0)
        if bootstrap_completed is None
        else int(bool(bootstrap_completed))
    )
    sync_at = now_str() if synced else state.get("last_sync_at")
    conn.execute(
        """UPDATE website_inquiry_sync_state
           SET last_remote_id=?,bootstrap_completed=?,last_sync_at=?,
               last_error=?,updated_at=?
           WHERE scope=?""",
        (cursor, boot, sync_at, last_error, now_str(), _SCOPE),
    )


def _load_deploy_env(path: str) -> dict[str, str]:
    env_path = Path(path).expanduser()
    if not env_path.is_file():
        raise WebsiteInquirySyncError(f"website deploy env not found: {env_path}")
    out: dict[str, str] = {}
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        try:
            parts = shlex.split(value, comments=False, posix=True)
        except ValueError as exc:
            raise WebsiteInquirySyncError(f"invalid deploy env value for {key}: {exc}") from exc
        parsed = parts[0] if parts else ""
        parsed = os.path.expanduser(os.path.expandvars(parsed))
        out[key] = parsed
    return out


_REMOTE_FETCH_SCRIPT = r"""set -Eeuo pipefail
ROOT="$1"
AFTER="$2"
LIMIT="$3"
CONFIG_FILE="$4"
cd "$ROOT"
php -- "$AFTER" "$LIMIT" "$CONFIG_FILE" <<'PHP'
<?php
$after = (int)($argv[1] ?? -1);
$limit = max(1, min((int)($argv[2] ?? 20), 100));
$configFile = (string)($argv[3] ?? "");
if (!in_array($configFile, ["config/database.php", "config/database_mysql.php"], true)) {
    throw new RuntimeException("Unexpected remote DB configuration filename");
}
$config = (require $configFile)["database"];
$dsn = "mysql:host={$config["host"]};port={$config["port"]};dbname={$config["dbname"]};charset=utf8mb4";
$pdo = new PDO($dsn, $config["user"], $config["passwd"], [
    PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
    PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
]);
$columns = [];
foreach ($pdo->query("SHOW COLUMNS FROM ay_message")->fetchAll() as $row) {
    $columns[(string)$row["Field"]] = true;
}
$required = ["id","acode","company","contacts","email","mobile","content","create_time"];
$missing = [];
foreach ($required as $name) {
    if (!isset($columns[$name])) $missing[] = $name;
}
$maxId = (int)$pdo->query("SELECT COALESCE(MAX(id),0) FROM ay_message")->fetchColumn();
if ($missing) {
    echo json_encode([
        "ok" => false,
        "schema_ready" => false,
        "missing" => $missing,
        "max_id" => $maxId,
        "records" => [],
    ], JSON_UNESCAPED_UNICODE), PHP_EOL;
    exit(0);
}
if ($after < 0) {
    echo json_encode([
        "ok" => true,
        "schema_ready" => true,
        "max_id" => $maxId,
        "records" => [],
    ], JSON_UNESCAPED_UNICODE), PHP_EOL;
    exit(0);
}
$stmt = $pdo->prepare(
    "SELECT id,acode,company,contacts,email,mobile,content,create_time
       FROM ay_message
      WHERE id > ?
      ORDER BY id ASC
      LIMIT " . $limit
);
$stmt->execute([$after]);
echo json_encode([
    "ok" => true,
    "schema_ready" => true,
    "max_id" => $maxId,
    "records" => $stmt->fetchAll(),
], JSON_UNESCAPED_UNICODE), PHP_EOL;
PHP
"""


_REMOTE_ATTACHMENT_SCRIPT = r"""set -Eeuo pipefail
ROOT="$1"
TOKEN="$2"
php -- "$ROOT" "$TOKEN" <<'PHP'
<?php
$root = realpath($argv[1]);
$token = (string)$argv[2];
if (!$root || basename($root) !== 'public_html' ||
    !preg_match('/^[0-9a-f]{32}\.(pdf|docx|xlsx|txt)$/D', $token)) exit(2);
$dir = realpath(dirname($root) . '/.lanjing-inquiry-uploads');
if (!$dir || is_link($dir) || strpos($dir . '/', $root . '/') === 0) exit(3);
$path = $dir . '/' . $token;
if (is_link($path) || !is_file($path) || realpath($path) !== $path ||
    filesize($path) < 1 || filesize($path) > 5242880) exit(4);
readfile($path);
PHP
"""


def fetch_private_attachment(token: str) -> bytes:
    """Authenticated CRM routes only. Bytes never traverse a public website URL."""
    if not _IS_LANJING or not re.fullmatch(r"[0-9a-f]{32}\.(pdf|docx|xlsx|txt)", token):
        raise WebsiteInquirySyncError("Invalid Lanjing website attachment token")
    cfg = _load_deploy_env(_DEPLOY_ENV)
    required = ("SSH_HOST", "SSH_PORT", "SSH_USER", "SSH_KEY", "REMOTE_ROOT")
    if (any(not cfg.get(key) for key in required) or
            "lanjingchemical.com/public_html" not in cfg["REMOTE_ROOT"]):
        raise WebsiteInquirySyncError("Website attachment host is not configured safely")
    command = "bash -s -- {} {}".format(shlex.quote(cfg["REMOTE_ROOT"]), shlex.quote(token))
    ssh = ["ssh", "-i", str(Path(cfg["SSH_KEY"]).expanduser()),
           "-p", str(cfg["SSH_PORT"]), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
           "-o", "StrictHostKeyChecking=yes", "-o", "LogLevel=ERROR",
           f'{cfg["SSH_USER"]}@{cfg["SSH_HOST"]}', command]
    try:
        result = subprocess.run(ssh, input=_REMOTE_ATTACHMENT_SCRIPT.encode(),
                                capture_output=True, timeout=_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WebsiteInquirySyncError("Private attachment retrieval failed") from exc
    if result.returncode or not 0 < len(result.stdout) <= 5242880:
        raise WebsiteInquirySyncError("Private attachment not found or unavailable")
    return result.stdout


def _fetch_remote(after_id: int | None, *, limit: int) -> dict[str, Any]:
    cfg = _load_deploy_env(_DEPLOY_ENV)
    required = ("SSH_HOST", "SSH_PORT", "SSH_USER", "SSH_KEY", "REMOTE_ROOT")
    missing = [key for key in required if not cfg.get(key)]
    if missing:
        raise WebsiteInquirySyncError(
            "website deploy env missing: " + ",".join(missing)
        )

    # Hard site separation: never aim a Lanjing sync at the Luoke web root.
    if _IS_LANJING and "lanjing" not in cfg["REMOTE_ROOT"].lower():
        raise WebsiteInquirySyncError("Lanjing website sync refused non-Lanjing remote root")
    if not _IS_LANJING and "luoke" not in cfg["REMOTE_ROOT"].lower():
        raise WebsiteInquirySyncError("Luoke website sync refused non-Luoke remote root")
    key = str(Path(cfg["SSH_KEY"]).expanduser())
    target = f'{cfg["SSH_USER"]}@{cfg["SSH_HOST"]}'
    remote_cmd = "bash -s -- {} {} {} {}".format(
        shlex.quote(cfg["REMOTE_ROOT"]),
        -1 if after_id is None else int(after_id),
        int(limit),
        shlex.quote(_REMOTE_CONFIG_FILE),
    )
    cmd = [
        "ssh",
        "-i", key,
        "-p", str(cfg["SSH_PORT"]),
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=20",
        "-o", "ConnectionAttempts=3",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "LogLevel=ERROR",
        target,
        remote_cmd,
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=_REMOTE_FETCH_SCRIPT,
            text=True,
            capture_output=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WebsiteInquirySyncError(f"website SSH fetch failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        message = detail[-1] if detail else f"ssh exit {proc.returncode}"
        raise WebsiteInquirySyncError(f"website SSH fetch failed: {message[:300]}")
    try:
        payload = json.loads((proc.stdout or "").strip())
    except json.JSONDecodeError as exc:
        raise WebsiteInquirySyncError("website SSH fetch returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise WebsiteInquirySyncError("website SSH fetch returned invalid payload")
    if not payload.get("schema_ready"):
        missing_cols = ",".join(payload.get("missing") or [])
        raise WebsiteInquirySyncError(
            f"website inquiry schema not ready; missing columns: {missing_cols}"
        )
    if not payload.get("ok"):
        raise WebsiteInquirySyncError("website inquiry fetch failed")
    return payload


def _clean(value: Any, *, max_len: int = 4000) -> str:
    text = str(value or "").strip()
    return text[:max_len]


def _spam_reason(record: dict[str, Any]) -> str | None:
    """Quarantine only strong multi-signal junk, never missing SKUs/free mail alone."""
    company = _clean(record.get("company"), max_len=240)
    contact = _clean(record.get("contacts"), max_len=160)
    content = _clean(record.get("content"), max_len=12000)
    words = re.findall(r"[a-zA-Z]{7,}", content)
    # Long uninterrupted keyboard-like words are distinctive of scripted junk.
    nonsense = len(words) >= 3 and sum(
        bool(re.search(r"(?i)[bcdfghjklmnpqrstvwxyz]{5,}", word))
        for word in words
    ) >= 2
    fake_identity = bool(re.fullmatch(r"[+\d\s().-]{8,}", contact))
    brand_impersonation = company.casefold() in {
        "google", "microsoft", "amazon", "facebook", "apple"
    }
    if nonsense and fake_identity and brand_impersonation:
        return "random-looking message; numeric contact; generic major-brand company"
    return None


_ATTACHMENT_TOKEN_RE = re.compile(r"(?:^|\n)Website Attachment Token: ([0-9a-f]{32}\.(?:pdf|docx|xlsx|txt))(?:\n|$)")
_ATTACHMENT_LABEL_RE = re.compile(r"(?:^|\n)Website Attachment: ([^\r\n]{1,180})(?:\n|$)")


def attachment_details(content: str) -> dict[str, str] | None:
    """Parse only our server-issued opaque reference; never trust an arbitrary path."""
    token = _ATTACHMENT_TOKEN_RE.search(content or "")
    if not token:
        return None
    label = _ATTACHMENT_LABEL_RE.search(content or "")
    return {"token": token.group(1), "label": label.group(1) if label else "Attachment"}


def _audit_insert(
    conn,
    record: dict[str, Any],
    *,
    status: str,
    error: str | None = None,
    customer_id: str | None = None,
    contact_id: str | None = None,
    event_id: str | None = None,
    task_id: str | None = None,
) -> None:
    now = now_str()
    conn.execute(
        """INSERT INTO website_inbound(
             id,remote_message_id,remote_acode,company,contact_name,email,phone,content,
             remote_created_at,customer_id,contact_id,event_id,task_id,status,error,
             created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            f"WEB-{int(record['id']):010d}",
            int(record["id"]),
            _clean(record.get("acode"), max_len=20),
            _clean(record.get("company"), max_len=240),
            _clean(record.get("contacts"), max_len=160),
            C.norm_email(record.get("email")) or None,
            C.norm_phone(record.get("mobile")) or None,
            _clean(record.get("content"), max_len=12000),
            _clean(record.get("create_time"), max_len=40),
            customer_id, contact_id, event_id, task_id, status, error, now, now,
        ),
    )


def _touch_customer(conn, customer_id: str, occurred_at: str | None) -> None:
    row = conn.execute(
        "SELECT first_touch_at,last_touch_at FROM customers WHERE id=?", (customer_id,)
    ).fetchone()
    if not row:
        return
    when = _clean(occurred_at, max_len=40) or now_str()
    first = row["first_touch_at"] or when
    candidates = [x for x in (row["last_touch_at"], when) if x]
    last = max(candidates) if candidates else when
    conn.execute(
        """UPDATE customers
              SET first_touch_at=?,last_touch_at=?,updated_at=?
            WHERE id=?""",
        (first, last, now_str(), customer_id),
    )


def _ingest_record(conn, record: dict[str, Any], *, manual_release: bool = False) -> dict[str, Any]:
    remote_id = int(record.get("id") or 0)
    if remote_id <= 0:
        raise ValueError("remote message id is invalid")

    existing = conn.execute(
        "SELECT * FROM website_inbound WHERE remote_message_id=?", (remote_id,)
    ).fetchone()
    if existing:
        return {
            "remote_message_id": remote_id,
            "duplicate": True,
            "status": existing["status"],
            "customer_id": existing["customer_id"],
            "event_id": existing["event_id"],
        }

    company = _clean(record.get("company"), max_len=240)
    contact_name = _clean(record.get("contacts"), max_len=160)
    email = C.norm_email(record.get("email"))
    phone = C.norm_phone(record.get("mobile"))
    content = _clean(record.get("content"), max_len=12000)
    occurred = _clean(record.get("create_time"), max_len=40) or now_str()

    if _IS_LANJING and not manual_release:
        spam_reason = _spam_reason(record)
        if spam_reason:
            _audit_insert(conn, record, status="spam_quarantined", error=spam_reason)
            return {
                "remote_message_id": remote_id,
                "status": "spam_quarantined",
                "error": spam_reason,
            }

    problems = []
    if not company:
        problems.append("company missing")
    if not contact_name:
        problems.append("contact missing")
    if not email or not C.looks_like_email(email):
        problems.append("valid email missing")
    if not content:
        problems.append("message content missing")

    if problems:
        error = "; ".join(problems)
        _audit_insert(conn, record, status="needs_review", error=error)
        NS.upsert_notification(
            conn,
            dedupe_key=f"website-inquiry-needs-review:{remote_id}",
            kind="website_inquiry_needs_review",
            severity="warning",
            title="官网询盘需要人工核对",
            body=f"Website message #{remote_id}: {error}",
        )
        return {
            "remote_message_id": remote_id,
            "status": "needs_review",
            "error": error,
        }

    domain = C.email_domain(email)
    customer_id, customer_action = C.upsert_customer(
        conn,
        IdGen(conn, "customers", "CUS"),
        name=company,
        domain=domain,
        email=email,
        phone=phone,
        source_file=_SITE_DOMAIN,
        source_ref=f"message:{remote_id}",
        source_primary="Website Inquiry",
        priority="A",
    )
    has_primary_contact = bool(conn.execute(
        "SELECT 1 FROM contacts WHERE customer_id=? AND is_primary=1 LIMIT 1",
        (customer_id,),
    ).fetchone())
    contact_id = C.add_contact(
        conn,
        IdGen(conn, "contacts", "CON"),
        customer_id,
        name=contact_name,
        email=email,
        email_type="business" if domain else None,
        phone=phone,
        is_primary=0 if has_primary_contact else 1,
        source="Website Inquiry",
        notes=f"{_SITE_DOMAIN} message #{remote_id}",
    )

    is_sample = bool(re.search(r"(?:^|\n)Inquiry Type: Sample Request(?:\n|$)", content))
    subject = f"{'官网样品申请' if is_sample else '官网询盘'} · {company}"
    event_id = C.add_event(
        conn,
        IdGen(conn, "events", "EVT"),
        customer_id,
        channel="web_form",
        direction="in",
        event_type="样品申请" if is_sample else "询价",
        occurred_at_bj=occurred,
        subject=subject,
        body=content,
        summary=f"{'官网样品申请' if is_sample else '官网表单询盘'}：{content[:240]}",
        outcome="待处理",
        source=f"{_SITE_DOMAIN} website form",
        contact_id=contact_id,
        message_id=f"website:{remote_id}",
    )
    if not event_id:
        source_hash = C.make_source_hash(
            "web_form", "in", occurred, email or phone or None, subject, content
        )
        row = conn.execute(
            "SELECT id,customer_id FROM events WHERE source_hash=?", (source_hash,)
        ).fetchone()
        if not row or row["customer_id"] != customer_id:
            raise RuntimeError(
                f"website message {remote_id} collided with unrelated CRM event"
            )
        event_id = row["id"]

    conn.execute("UPDATE events SET intent=? WHERE id=?", ("样品申请" if is_sample else "询价", event_id))
    _touch_customer(conn, customer_id, occurred)

    context_invalidation = RDG.invalidate_for_new_reply(
        conn,
        customer_id,
        new_event_id=event_id,
        new_reply_at_bj=occurred,
    )
    stale_tasks = IRT.close_stale_no_reply_tasks(
        conn,
        customer_id,
        reply_event_id=event_id,
        reply_at_bj=occurred,
    )
    review = IRT.ensure_reply_review_task(
        conn,
        customer_id,
        reply_event_id=event_id,
        channel="web_form",
        subject=subject,
        body=content,
        reply_at_bj=occurred,
        actor="website_inquiry_sync",
    )
    task_id = review.get("id")

    inbound_id = f"INB-WEB-{remote_id:010d}"
    now = now_str()
    ai_ignored_at = None
    ai_ignored_reason = None
    if not task_id:
        ai_ignored_at = now
        reason_bits = [
            key for key in (
                "acknowledgementOnly",
                "handledByNewerReply",
                "handledByOutbound",
                "handledByExistingTask",
            )
            if review.get(key)
        ]
        ai_ignored_reason = "website inquiry already handled: " + (
            ",".join(reason_bits) or "reply_review_not_created"
        )

    conn.execute(
        """INSERT INTO email_inbound(
             id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
             in_reply_to,references_json,from_name,from_addr,to_json,cc_json,
             subject,body_text,body_html,body_truncated,attachments_json,received_at_bj,
             kind,match_status,match_method,customer_id,contact_id,outbox_id,
             outbound_event_id,task_id,event_id,ai_ignored_at,ai_ignored_reason,
             created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            inbound_id,
            "website-form",
            _SNAPSHOT_UIDVALIDITY,
            str(remote_id),
            None,
            None,
            None,
            "[]",
            contact_name,
            email,
            json.dumps([_SITE_MAILBOX], ensure_ascii=False),
            "[]",
            f"Website {'sample request' if is_sample else 'inquiry'} - {company}",
            content,
            None,
            0,
            "[]",
            occurred,
            "reply",
            "applied",
            "website_form",
            customer_id,
            contact_id,
            None,
            None,
            task_id,
            event_id,
            ai_ignored_at,
            ai_ignored_reason,
            now,
            now,
        ),
    )

    _audit_insert(
        conn,
        record,
        status="applied",
        customer_id=customer_id,
        contact_id=contact_id,
        event_id=event_id,
        task_id=task_id,
    )
    NS.upsert_notification(
        conn,
        dedupe_key=f"website-inquiry-received:{remote_id}",
        kind="website_inquiry_received",
        severity="info",
        title=f"收到官网询盘：{company}",
        body=f"{contact_name} · {email}" + (f" · {phone}" if phone else ""),
        customer_id=customer_id,
    )
    return {
        "remote_message_id": remote_id,
        "status": "applied",
        "customer_id": customer_id,
        "customer_action": customer_action,
        "contact_id": contact_id,
        "event_id": event_id,
        "task_id": task_id,
        "inbound_id": inbound_id,
        "reply_review": review,
        "context_invalidation": context_invalidation,
        "stale_tasks": stale_tasks,
        "ai_eligible": not bool(ai_ignored_at),
    }


def release_quarantined(message_id: int) -> dict[str, Any]:
    """Explicit admin release through the existing inquiry/reply workflow."""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM website_inbound WHERE remote_message_id=? AND status='spam_quarantined'",
            (int(message_id),),
        ).fetchone()
        if not row:
            raise ValueError("Quarantined inquiry not found")
        record = {
            "id": row["remote_message_id"], "acode": row["remote_acode"],
            "company": row["company"], "contacts": row["contact_name"],
            "email": row["email"], "mobile": row["phone"],
            "content": row["content"], "create_time": row["remote_created_at"],
        }
        conn.execute("DELETE FROM website_inbound WHERE remote_message_id=?", (int(message_id),))
        result = _ingest_record(conn, record, manual_release=True)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def sync_once(
    *,
    limit: int | None = None,
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    fetch = fetcher or _fetch_remote
    batch_limit = max(1, min(int(limit or _LIMIT), 100))
    with _sync_lock:
        conn = get_conn()
        try:
            state = _ensure_state(conn)
            conn.commit()
        finally:
            conn.close()

        cursor = int(state.get("last_remote_id") or 0)
        # The freshly initialized Lanjing website was verified to have no
        # historical submissions at cutover. Import from ID 0 rather than
        # silently skipping the first real inquiry arriving during startup.
        # Preserve original Luoke bootstrap behavior for legacy tests/history.
        if not int(state.get("bootstrap_completed") or 0) and not _IS_LANJING:
            try:
                payload = fetch(None, limit=batch_limit)
                max_id = int(payload.get("max_id") or 0)
            except Exception as exc:
                conn = get_conn()
                try:
                    _set_state(conn, last_error=str(exc), synced=True)
                    conn.commit()
                finally:
                    conn.close()
                return {
                    "ok": False,
                    "bootstrapped": False,
                    "checked": 0,
                    "applied": 0,
                    "needs_review": 0,
                    "duplicates": 0,
                    "last_remote_id": cursor,
                    "error": str(exc),
                }
            conn = get_conn()
            try:
                _set_state(
                    conn,
                    last_remote_id=max_id,
                    bootstrap_completed=True,
                    last_error=None,
                    synced=True,
                )
                conn.commit()
            finally:
                conn.close()
            return {
                "ok": True,
                "bootstrapped": True,
                "checked": 0,
                "applied": 0,
                "needs_review": 0,
                "duplicates": 0,
                "last_remote_id": max_id,
                "at": now_str(),
            }

        try:
            payload = fetch(cursor, limit=batch_limit)
            records = list(payload.get("records") or [])
        except Exception as exc:
            conn = get_conn()
            try:
                _set_state(conn, last_error=str(exc), synced=True)
                conn.commit()
            finally:
                conn.close()
            return {
                "ok": False,
                "bootstrapped": False,
                "checked": 0,
                "applied": 0,
                "needs_review": 0,
                "duplicates": 0,
                "last_remote_id": cursor,
                "error": str(exc),
            }

        summary = {
            "ok": True,
            "bootstrapped": False,
            "checked": 0,
            "applied": 0,
            "needs_review": 0,
            "duplicates": 0,
            "last_remote_id": cursor,
            "stopped_on_error": False,
            "batch_limit": batch_limit,
        }
        for record in records:
            remote_id = int(record.get("id") or 0)
            if remote_id <= cursor:
                continue
            summary["checked"] += 1
            conn = get_conn()
            try:
                result = _ingest_record(conn, record)
                if result.get("duplicate"):
                    summary["duplicates"] += 1
                else:
                    status_name = result.get("status") or "applied"
                    summary[status_name] = summary.get(status_name, 0) + 1
                _set_state(
                    conn,
                    last_remote_id=remote_id,
                    bootstrap_completed=True,
                    last_error=None,
                    synced=True,
                )
                conn.commit()
                cursor = remote_id
                summary["last_remote_id"] = cursor
            except Exception as exc:
                conn.rollback()
                summary["ok"] = False
                summary["stopped_on_error"] = True
                summary["error"] = f"message {remote_id}: {exc}"
                try:
                    _set_state(
                        conn,
                        last_remote_id=cursor,
                        bootstrap_completed=True,
                        last_error=summary["error"],
                        synced=True,
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                break
            finally:
                conn.close()

        if not records and summary["ok"]:
            conn = get_conn()
            try:
                _set_state(
                    conn,
                    last_remote_id=cursor,
                    bootstrap_completed=True,
                    last_error=None,
                    synced=True,
                )
                conn.commit()
            finally:
                conn.close()

        summary["at"] = now_str()
        return summary


def runtime_snapshot() -> dict[str, Any]:
    """In-process health only. Does not touch website, database or secrets."""
    return {"enabled":_ENABLED,
            "thread_alive":bool(_thread and _thread.is_alive()),
            "interval_seconds":_INTERVAL}


def status(*, recent_limit: int = 20) -> dict[str, Any]:
    conn = get_conn()
    try:
        state = _ensure_state(conn)
        conn.commit()
        counts = {
            row["status"]: row["n"]
            for row in conn.execute(
                "SELECT status,COUNT(*) n FROM website_inbound GROUP BY status"
            )
        }

        # Website inquiries use email_inbound only as an internal AI-analysis adapter.
        # This operational snapshot makes the whole pipeline observable without
        # creating another mutable state machine.
        pipeline = {
            "ai_eligible": conn.execute(
                """SELECT COUNT(*)
                     FROM email_inbound
                    WHERE match_method='website_form'
                      AND ai_ignored_at IS NULL"""
            ).fetchone()[0],
            "ai_pending": conn.execute(
                """SELECT COUNT(*)
                     FROM email_inbound i
                     LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
                    WHERE i.match_method='website_form'
                      AND i.ai_ignored_at IS NULL
                      AND a.id IS NULL"""
            ).fetchone()[0],
            "ai_analyzed": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                    WHERE i.match_method='website_form'
                      AND a.status='analyzed'"""
            ).fetchone()[0],
            "ai_needs_review": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                    WHERE i.match_method='website_form'
                      AND a.status='needs_review'"""
            ).fetchone()[0],
            "ai_failed": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                    WHERE i.match_method='website_form'
                      AND a.status='failed'"""
            ).fetchone()[0],
            "analyzed_without_draft": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                     LEFT JOIN email_outbox o ON o.id=a.reply_outbox_id
                    WHERE i.match_method='website_form'
                      AND a.status='analyzed'
                      AND (a.reply_outbox_id IS NULL OR o.id IS NULL)"""
            ).fetchone()[0],
            "awaiting_approval": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                     JOIN email_outbox o ON o.id=a.reply_outbox_id
                    WHERE i.match_method='website_form'
                      AND o.status='awaiting_approval'"""
            ).fetchone()[0],
            "approved_or_scheduled": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                     JOIN email_outbox o ON o.id=a.reply_outbox_id
                    WHERE i.match_method='website_form'
                      AND o.status IN ('approved','scheduled','sending')"""
            ).fetchone()[0],
            "sent": conn.execute(
                """SELECT COUNT(*)
                     FROM email_reply_analysis a
                     JOIN email_inbound i ON i.id=a.inbound_id
                     JOIN email_outbox o ON o.id=a.reply_outbox_id
                    WHERE i.match_method='website_form'
                      AND o.status IN ('sent','sent_archive_failed')"""
            ).fetchone()[0],
        }
        pipeline["requires_attention"] = (
            int(pipeline["ai_needs_review"] or 0)
            + int(pipeline["ai_failed"] or 0)
            + int(pipeline["analyzed_without_draft"] or 0)
        )

        recent = [
            dict(row)
            for row in conn.execute(
                """SELECT w.remote_message_id,w.remote_acode,w.company,w.contact_name,
                          w.customer_id,w.event_id,w.task_id,w.status,w.error,
                          w.remote_created_at,w.updated_at,w.content,
                          i.id AS inbound_id,i.ai_ignored_at,i.ai_ignored_reason,
                          a.status AS ai_status,a.reply_outbox_id,
                          o.status AS draft_status,o.approval_status
                     FROM website_inbound w
                     LEFT JOIN email_inbound i
                       ON i.imap_folder='website-form'
                      AND i.imap_uid=CAST(w.remote_message_id AS TEXT)
                     LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
                     LEFT JOIN email_outbox o ON o.id=a.reply_outbox_id
                    ORDER BY w.remote_message_id DESC
                    LIMIT ?""",
                (max(1, min(int(recent_limit), 100)),),
            )
        ]
        for item in recent:
            info = attachment_details(item.pop('content') or '')
            item['attachment_name'] = info['label'].split(' (', 1)[0] if info else None
            item['has_attachment'] = bool(info)
        return {
            "ok": True,
            "company_id": _ACTIVE_COMPANY,
            "website_domain": _SITE_DOMAIN,
            "remote_config": _REMOTE_CONFIG_FILE,
            "enabled": _ENABLED,
            "thread_alive": bool(_thread and _thread.is_alive()),
            "interval_seconds": _INTERVAL,
            "limit": _LIMIT,
            "deploy_env_present": Path(_DEPLOY_ENV).expanduser().is_file(),
            "state": state,
            "counts": counts,
            "pipeline": pipeline,
            "recent": recent,
        }
    finally:
        conn.close()


def _loop() -> None:
    import release_drain as DRAIN
    while not _stop.is_set():
        try:
            DRAIN.run("crm",sync_once)
        except Exception as exc:
            print("[website-inquiry-sync]", exc)
        if _stop.wait(_INTERVAL):
            break


def start() -> None:
    global _thread
    if not _ENABLED or (_thread and _thread.is_alive()):
        return
    _stop.clear()
    _thread = threading.Thread(
        target=_loop, name="crm-website-inquiry-sync", daemon=True
    )
    _thread.start()


def stop() -> None:
    _stop.set()
