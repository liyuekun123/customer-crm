"""Durable Web Push delivery for the small set of CRM states that require a human.

Phase 1 deliberately pushes only:
- a newly active Email/WhatsApp approval item;
- an open task whose processing_state is needs_human;
- an open P1 high-risk task.

The worker reconciles durable CRM state instead of sending inline from business
code.  This keeps approval/send paths fail-closed: push failure can never change
or repeat an outbound message.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import threading
import time
import uuid
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid02
from pywebpush import WebPushException, webpush

from db import get_conn, now_str
import acquisition_supply_alert_service as SUPPLY_ALERTS
import multi_sales_push_scope as PUSH_SCOPE
import luoke_business_context as BRAND
import alert_policy as ALERT_POLICY


ENABLED = os.environ.get("CRM_WEB_PUSH_ENABLED", "1").strip().lower() in {"1", "true", "yes"}
INTERVAL_SECONDS = max(10, int(os.environ.get("CRM_WEB_PUSH_INTERVAL_SECONDS", "15")))
SUPPLY_RECONCILE_INTERVAL_SECONDS = max(
    60,
    int(os.environ.get("CRM_WEB_PUSH_SUPPLY_RECONCILE_INTERVAL_SECONDS", "300")),
)
BATCH_LIMIT = max(1, min(100, int(os.environ.get("CRM_WEB_PUSH_BATCH_LIMIT", "25"))))
VAPID_KEYCHAIN_SERVICE = os.environ.get(
    "CRM_WEB_PUSH_VAPID_KEYCHAIN_SERVICE", "com.luoke.crm.webpush.vapid"
).strip()
VAPID_KEYCHAIN_ACCOUNT = os.environ.get(
    "CRM_WEB_PUSH_VAPID_KEYCHAIN_ACCOUNT", "vapid"
).strip()
VAPID_SUBJECT = os.environ.get(
    "CRM_WEB_PUSH_VAPID_SUBJECT", "mailto:alexli@luokechem.com"
).strip()

_stop = threading.Event()
_thread: threading.Thread | None = None
_supply_reconcile_lock = threading.Lock()
_last_supply_reconcile_monotonic: float = 0.0
SUPPLY_NOTIFICATION_PUSH = {
    "acquisition_v3_health_attention": ("needs_human", "澜晶 CRM · 获客异常需处理", 2),
    "acquisition_supply_stalled": ("p1", "Luoke CRM · 自动获客停滞", 1),
    "acquisition_supply_starvation": ("p1", "Luoke CRM · 自动获客供给不足", 1),
    "acquisition_quality_starvation": ("needs_human", "Luoke CRM · 获客质量需要人工检查", 2),
    "orchestrator_supervisor_failure": ("p1", "CRM 后台编排异常/停摆", 1),
    "email_bounce_poison_pill": ("p1", "CRM 退信同步隔离异常邮件", 1),
}



def _subscription_id(endpoint: str) -> str:
    return "WPS-" + hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]


def _delivery_id(source_key: str, activation_no: int, subscription_id: str) -> str:
    raw = f"{source_key}|{activation_no}|{subscription_id}"
    return "WPD-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:28]


def _keychain_private_key() -> str:
    override = os.environ.get("CRM_WEB_PUSH_VAPID_PRIVATE_KEY", "").strip()
    if override:
        return override
    try:
        proc = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                VAPID_KEYCHAIN_SERVICE,
                "-a",
                VAPID_KEYCHAIN_ACCOUNT,
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("cannot read Web Push VAPID key from macOS Keychain") from exc
    value = proc.stdout.strip() if proc.returncode == 0 else ""
    if not value:
        raise RuntimeError("Web Push VAPID key is missing from macOS Keychain")
    return value


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def public_key() -> str:
    """Return the uncompressed P-256 public key for PushManager.subscribe()."""
    vapid = Vapid02.from_string(_keychain_private_key())
    raw = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return _b64url(raw)


def configured() -> bool:
    if not ENABLED:
        return False
    try:
        return bool(public_key())
    except Exception:
        return False


def upsert_subscription(
    conn,
    *,
    endpoint: str,
    p256dh: str,
    auth: str,
    user_agent: str | None = None,
    device_label: str | None = None,
    user_id: str | None = None,
) -> dict[str, Any]:
    endpoint = str(endpoint or "").strip()
    p256dh = str(p256dh or "").strip()
    auth = str(auth or "").strip()
    if not endpoint.startswith("https://"):
        raise ValueError("push subscription endpoint must be HTTPS")
    if not p256dh or not auth:
        raise ValueError("push subscription keys are required")

    if PUSH_SCOPE.push_scoped_mode():
        if not user_id:
            raise ValueError("Employee identity required for push registration")
        row=conn.execute("SELECT role FROM crm_users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError("Employee identity not active")
        try:
            PUSH_SCOPE.validate_subscription_change(
                conn,endpoint,user_id,row[0],registering=True)
        except PUSH_SCOPE.PushScopeError as exc:
            raise ValueError(str(exc)) from exc
    now = now_str()
    sid = _subscription_id(endpoint)
    existing = conn.execute(
        "SELECT id,created_at FROM web_push_subscriptions WHERE endpoint=?",
        (endpoint,),
    ).fetchone()
    created_at = existing["created_at"] if existing and existing["created_at"] else now
    conn.execute(
        """INSERT INTO web_push_subscriptions
           (id,endpoint,p256dh,auth,user_agent,device_label,enabled,
            failure_count,last_error,last_success_at,created_at,updated_at,user_id)
           VALUES (?,?,?,?,?,?,1,0,NULL,NULL,?,?,?)
           ON CONFLICT(endpoint) DO UPDATE SET
             p256dh=excluded.p256dh,
             auth=excluded.auth,
             user_agent=excluded.user_agent,
             device_label=excluded.device_label,
             enabled=1,
             failure_count=0,
             last_error=NULL,
             user_id=COALESCE(excluded.user_id,web_push_subscriptions.user_id),
             updated_at=excluded.updated_at""",
        (sid, endpoint, p256dh, auth, user_agent, device_label, created_at, now, user_id),
    )
    row = conn.execute(
        """SELECT id,device_label,enabled,failure_count,last_success_at,created_at,updated_at
           FROM web_push_subscriptions WHERE endpoint=?""",
        (endpoint,),
    ).fetchone()
    return dict(row)


def disable_subscription(conn, endpoint: str, *, user_id: str | None = None) -> bool:
    if PUSH_SCOPE.push_scoped_mode():
        if not user_id:
            raise ValueError("Employee identity required for push removal")
        row=conn.execute("SELECT role FROM crm_users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise ValueError("Employee identity not found")
        try:
            PUSH_SCOPE.validate_subscription_change(
                conn,endpoint,user_id,row[0],registering=False)
        except PUSH_SCOPE.PushScopeError as exc:
            raise ValueError(str(exc)) from exc
        cur=conn.execute(
            "UPDATE web_push_subscriptions SET enabled=0,updated_at=? WHERE endpoint=? AND user_id=?",
            (now_str(),str(endpoint or "").strip(),user_id),
        )
    else:
        cur=conn.execute(
            "UPDATE web_push_subscriptions SET enabled=0,updated_at=? WHERE endpoint=?",
            (now_str(),str(endpoint or "").strip()),
        )
    return bool(cur.rowcount)


def _active_sources(conn) -> dict[str, dict[str, Any]]:
    active: dict[str, dict[str, Any]] = {}

    for row in conn.execute(
        """SELECT o.id,o.customer_id,o.subject,o.to_addr,o.status,o.updated_at,
                  c.name customer_name
           FROM email_outbox o
           LEFT JOIN customers c ON c.id=o.customer_id
           WHERE o.status IN ('draft','awaiting_approval')
             AND o.review_held_at IS NULL
           ORDER BY o.created_at,o.id"""
    ):
        d = dict(row)
        active[f"approval:email:{d['id']}"] = {
            "category": "approval",
            "source_ref": d["id"],
            "title": "Luoke CRM · 新待审批邮件",
            "body": "有一条新的邮件需要你审核，点击进入待审批页面处理。",
            "target_url": f"/?view=approvals&email={d['id']}#approvals",
            "priority": 2,
            "source_updated_at": d.get("updated_at"),
        }

    for row in conn.execute(
        """SELECT o.id,o.customer_id,o.recipient_name,o.phone_e164,o.status,o.updated_at,
                  c.name customer_name
           FROM whatsapp_outbox o
           LEFT JOIN customers c ON c.id=o.customer_id
           WHERE o.status IN ('draft','awaiting_approval')
           ORDER BY o.created_at,o.id"""
    ):
        d = dict(row)
        active[f"approval:whatsapp:{d['id']}"] = {
            "category": "approval",
            "source_ref": d["id"],
            "title": "Luoke CRM · 新待审批 WhatsApp",
            "body": "有一条新的 WhatsApp 消息需要你审核，点击进入待审批页面处理。",
            "target_url": "/?view=approvals#approvals",
            "priority": 2,
            "source_updated_at": d.get("updated_at"),
        }

    p1_task_ids: set[str] = set()
    for row in conn.execute(
        """SELECT t.id,t.customer_id,t.action,t.updated_at,c.name customer_name
           FROM tasks t
           LEFT JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open'
             AND COALESCE(t.note,'') LIKE '【系统高风险异常待处理】%'
           ORDER BY t.updated_at,t.id"""
    ):
        d = dict(row)
        p1_task_ids.add(d["id"])
        active[f"p1:{d['id']}"] = {
            "category": "p1",
            "source_ref": d["id"],
            "title": "Luoke CRM · P1 高风险异常",
            "body": "有一项发送状态需要你确认；系统已保持 fail-closed，点击进入异常中心。",
            "target_url": "/?view=attention#attention",
            "priority": 1,
            "source_updated_at": d.get("updated_at"),
        }

    for row in conn.execute(
        """SELECT t.id,t.customer_id,t.action,t.updated_at,c.name customer_name
           FROM tasks t
           LEFT JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open' AND t.processing_state='needs_human'
           ORDER BY t.updated_at,t.id"""
    ):
        d = dict(row)
        if d["id"] in p1_task_ids:
            continue
        active[f"needs-human:{d['id']}"] = {
            "category": "needs_human",
            "source_ref": d["id"],
            "title": "Luoke CRM · 需要人工处理",
            "body": "CRM 出现新的人工处理事项，点击进入系统查看详情。",
            "target_url": "/?view=today#today",
            "priority": 2,
            "source_updated_at": d.get("updated_at"),
        }

    for row in conn.execute(
        """SELECT id,kind,severity,title,body,dedupe_key,updated_at
           FROM crm_notifications
           WHERE is_resolved=0
             AND kind IN (
               'acquisition_supply_stalled',
               'acquisition_supply_starvation',
               'acquisition_quality_starvation',
               'acquisition_v3_health_attention',
               'orchestrator_supervisor_failure',
               'email_bounce_poison_pill'
             )
           ORDER BY updated_at,id"""
    ):
        d = dict(row)
        meta = SUPPLY_NOTIFICATION_PUSH.get(str(d.get("kind") or ""))
        if not meta:
            continue
        category, fallback_title, priority = meta
        prefix = "p1" if category == "p1" else "needs-human"
        active[f"{prefix}:supply:{d['id']}"] = {
            "category": category,
            "source_ref": d["id"],
            "title": d.get("title") or fallback_title,
            "body": (d.get("body") or "自动获客出现需要人工处理的异常。")[:500],
            "target_url": "/?view=today#today",
            "priority": priority,
            "source_updated_at": d.get("updated_at"),
        }

    for row in conn.execute(
        """SELECT id,title,updated_at FROM crm_notifications
           WHERE kind='cadence_followup_draft_missing'
             AND is_resolved=0
           ORDER BY updated_at,id"""
    ):
        item=dict(row)
        active[f"needs-human:cadence:{item['id']}"]={
            "category":"needs_human","source_ref":item["id"],
            "title":"澜晶 CRM · 跟进到期未生成审核邮件",
            "body":"跟进任务到期后仍无待审核邮件，请查看任务与门禁；系统不会自动发送。",
            "target_url":"/?view=today#today",
            "priority":2,
            "source_updated_at":item.get("updated_at"),
        }

    # Company-level scheduler incidents are pushed only to signed admins.
    # One stable notification activation => one push per incident.
    system_kinds = sorted(ALERT_POLICY.ADMIN_P0_PUSH_KINDS)
    placeholders = ",".join("?" for _ in system_kinds)
    for row in conn.execute(
        f"""SELECT id,title,body,updated_at FROM crm_notifications
            WHERE is_resolved=0 AND kind IN ({placeholders})
            ORDER BY updated_at,id""", tuple(system_kinds)
    ):
        item = dict(row)
        active[f"p1:system:{item['id']}"] = {
            "category": "p1", "source_ref": item["id"],
            "title": item.get("title") or "澜晶 CRM · 严重调度异常",
            "body": (item.get("body") or "系统检测到严重自动调度异常。")[:500],
            "target_url": "/?view=attention#attention",
            "priority": 1,
            "source_updated_at": item.get("updated_at"),
        }

    # 4193 Lanjing cutover must not push old Luoke branding to customers'
    # devices. Only presentation labels change; legacy keys, subscriptions,
    # target routes, and delivery dedupe identities remain untouched.
    if BRAND.PUBLIC_BRAND == 'lanjing':
        for item in active.values():
            title = str(item.get('title') or '')
            if title.startswith('Luoke CRM · '):
                item['title'] = '澜晶 CRM · ' + title[len('Luoke CRM · '):]
    return active

def active_badge_count(conn) -> int:
    """App-icon badge count: approvals only (Email + WhatsApp)."""
    return sum(
        1 for item in _active_sources(conn).values()
        if item.get("category") == "approval"
    )



def _queue_deliveries(conn) -> int:
    inserted = 0
    states = [
        dict(r)
        for r in conn.execute(
            """SELECT * FROM web_push_alert_state
               WHERE active=1 AND category IN ('approval','needs_human','p1','test')"""
        )
    ]
    subscriptions = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM web_push_subscriptions WHERE enabled=1"
        )
    ]
    for state in states:
        for sub in subscriptions:
            if PUSH_SCOPE.push_scoped_mode() and (
                    not sub.get("user_id")
                    or not PUSH_SCOPE.source_visible(conn,sub["user_id"],state["source_key"])):
                continue
            # A device should not be flooded with alerts that were already active
            # before that device opted in. A later reactivation gets a fresh timestamp.
            if state["category"] != "test" and str(state["activated_at"] or "") < str(sub["created_at"] or ""):
                continue
            did = _delivery_id(state["source_key"], int(state["activation_no"]), sub["id"])
            cur = conn.execute(
                """INSERT INTO web_push_deliveries
                   (id,source_key,activation_no,subscription_id,status,attempts,
                    next_attempt_at,last_error,created_at,updated_at,sent_at)
                   VALUES (?,?,?,?, 'pending',0,NULL,NULL,?,?,NULL)
                   ON CONFLICT(id) DO NOTHING""",
                (
                    did,
                    state["source_key"],
                    int(state["activation_no"]),
                    sub["id"],
                    now_str(),
                    now_str(),
                ),
            )
            inserted += int(cur.rowcount or 0)
    return inserted


def reconcile_sources(conn, *, queue: bool = True) -> dict[str, Any]:
    """Mirror current actionable state into durable alert activations."""
    active = _active_sources(conn)
    now = now_str()
    reopened = 0
    created = 0

    for key, item in active.items():
        row = conn.execute(
            "SELECT * FROM web_push_alert_state WHERE source_key=?", (key,)
        ).fetchone()
        if not row:
            conn.execute(
                """INSERT INTO web_push_alert_state
                   (source_key,category,source_ref,title,body,target_url,priority,
                    active,activation_no,activated_at,source_updated_at,
                    first_seen_at,last_seen_at,resolved_at)
                   VALUES (?,?,?,?,?,?,?,1,1,?,?,?,?,NULL)""",
                (
                    key,
                    item["category"],
                    item["source_ref"],
                    item["title"],
                    item["body"][:500],
                    item["target_url"],
                    item["priority"],
                    now,
                    item.get("source_updated_at"),
                    now,
                    now,
                ),
            )
            created += 1
            continue

        d = dict(row)
        activation_no = int(d.get("activation_no") or 1)
        activated_at = d.get("activated_at") or now
        if not int(d.get("active") or 0):
            activation_no += 1
            activated_at = now
            reopened += 1
        conn.execute(
            """UPDATE web_push_alert_state
               SET category=?,source_ref=?,title=?,body=?,target_url=?,priority=?,
                   active=1,activation_no=?,activated_at=?,source_updated_at=?,
                   last_seen_at=?,resolved_at=NULL
               WHERE source_key=?""",
            (
                item["category"],
                item["source_ref"],
                item["title"],
                item["body"][:500],
                item["target_url"],
                item["priority"],
                activation_no,
                activated_at,
                item.get("source_updated_at"),
                now,
                key,
            ),
        )

    existing_active = [
        r["source_key"]
        for r in conn.execute(
            """SELECT source_key FROM web_push_alert_state
               WHERE active=1 AND category IN ('approval','needs_human','p1')"""
        )
    ]
    active_keys = set(active)
    resolved = 0
    for key in existing_active:
        if key in active_keys:
            continue
        cur = conn.execute(
            """UPDATE web_push_alert_state
               SET active=0,resolved_at=?,last_seen_at=?
               WHERE source_key=? AND active=1""",
            (now, now, key),
        )
        resolved += int(cur.rowcount or 0)

    queued = _queue_deliveries(conn) if queue else 0
    return {
        "active": len(active),
        "created": created,
        "reopened": reopened,
        "resolved": resolved,
        "queued": queued,
    }


def queue_test(conn, *, title: str | None = None, user_id: str | None = None) -> dict[str, Any]:
    if PUSH_SCOPE.push_scoped_mode() and not user_id:
        raise ValueError('signed employee required for a personal push test')
    if user_id:
        subscribed = conn.execute(
            "SELECT 1 FROM web_push_subscriptions WHERE enabled=1 AND user_id=? LIMIT 1",
            (user_id,)).fetchone()
    else:
        subscribed = conn.execute(
            "SELECT 1 FROM web_push_subscriptions WHERE enabled=1 LIMIT 1"
        ).fetchone()
    if not subscribed:
        raise ValueError("no enabled push subscription")
    now = now_str()
    key = ('test:user:'+user_id+':' if user_id else 'test:') + uuid.uuid4().hex
    brand = '澜晶 CRM' if BRAND.PUBLIC_BRAND == 'lanjing' else 'Luoke CRM'
    conn.execute(
        """INSERT INTO web_push_alert_state
           (source_key,category,source_ref,title,body,target_url,priority,
            active,activation_no,activated_at,source_updated_at,
            first_seen_at,last_seen_at,resolved_at)
           VALUES (?,?,?,?,?,?,?,1,1,?,?,?,?,NULL)""",
        (
            key,
            "test",
            user_id or key,
            title or brand+' 推送测试',
            '如果你看到这条通知，'+brand+' → iPhone Web Push 已经打通。',
            "/?view=today#today",
            2,
            now,
            now,
            now,
            now,
        ),
    )
    queued = _queue_deliveries(conn)
    return {"source_key": key, "queued": queued}


def _send_one(delivery: dict[str, Any], private_key: str) -> tuple[bool, int | None, str | None]:
    payload = json.dumps(
        {
            "title": delivery["title"],
            "body": delivery["body"],
            "tag": delivery["source_key"],
            "url": delivery["target_url"],
            "category": delivery["category"],
            "priority": delivery["priority"],
            "badge_count": max(0, int(delivery.get("badge_count") or 0)),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    subscription = {
        "endpoint": delivery["endpoint"],
        "keys": {"p256dh": delivery["p256dh"], "auth": delivery["auth"]},
    }
    try:
        response = webpush(
            subscription_info=subscription,
            data=payload,
            vapid_private_key=private_key,
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=3600,
            timeout=15,
        )
        return True, getattr(response, "status_code", None), None
    except WebPushException as exc:
        response = getattr(exc, "response", None)
        code = getattr(response, "status_code", None)
        return False, code, str(exc)[:1000]
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"[:1000]


def send_pending(conn, *, limit: int = BATCH_LIMIT,
                 source_key: str | None = None) -> dict[str, Any]:
    if not ENABLED:
        return {"enabled": False, "sent": 0, "failed": 0, "disabled_subscriptions": 0}
    try:
        private_key = _keychain_private_key()
    except Exception as exc:
        return {
            "enabled": True,
            "configured": False,
            "sent": 0,
            "failed": 0,
            "error": str(exc),
        }

    now = now_str()
    rows = [
        dict(r)
        for r in conn.execute(
            """SELECT d.*,s.endpoint,s.p256dh,s.auth,s.user_id,
                      a.category,a.title,a.body,a.target_url,a.priority
               FROM web_push_deliveries d
               JOIN web_push_subscriptions s ON s.id=d.subscription_id
               JOIN web_push_alert_state a ON a.source_key=d.source_key
              WHERE s.enabled=1
                AND d.status IN ('pending','retry')
                AND (CAST(? AS TEXT) IS NULL OR d.source_key=?)
                AND (d.next_attempt_at IS NULL OR d.next_attempt_at<=?)
              ORDER BY a.priority ASC,d.created_at ASC
              LIMIT ?""",
            (source_key, source_key, now, int(limit)),
        )
    ]
    sent = 0
    failed = 0
    disabled = 0

    badge_count = active_badge_count(conn) if not PUSH_SCOPE.push_scoped_mode() else 0
    for row in rows:
        row["badge_count"] = badge_count
        if PUSH_SCOPE.push_scoped_mode() and row.get("user_id"):
            row["badge_count"] = sum(
                1 for record in conn.execute(
                    "SELECT source_key FROM web_push_alert_state WHERE active=1 AND category='approval'"
                ) if PUSH_SCOPE.source_visible(conn,row["user_id"],record[0])
            )

    for row in rows:
        if PUSH_SCOPE.push_scoped_mode() and (
                not row.get("user_id")
                or not PUSH_SCOPE.source_visible(conn,row["user_id"],row["source_key"])):
            # A queued item can become stale after owner transfer or suspension.
            # Never deliver its contents to the former employee.
            conn.execute(
                """UPDATE web_push_deliveries
                   SET status='dead',last_error=?,next_attempt_at=NULL,updated_at=?
                   WHERE id=?""",
                ("employee_scope_revoked_or_unbound",now_str(),row["id"]),
            )
            conn.commit()
            continue
        if row["source_key"].startswith("needs-human:supply:"):
            n=conn.execute("""SELECT n.kind,n.is_resolved,a.active,a.activation_no FROM web_push_alert_state a
                JOIN crm_notifications n ON n.id=a.source_ref WHERE a.source_key=?""",(row["source_key"],)).fetchone()
            if n and n["kind"]=="acquisition_v3_health_attention" and (n["is_resolved"] or not n["active"] or n["activation_no"]!=row["activation_no"]):
                conn.execute("UPDATE web_push_deliveries SET status='dead',last_error='incident_resolved_or_superseded',next_attempt_at=NULL,updated_at=? WHERE id=?",(now_str(),row["id"]))
                conn.commit()
                continue
        if conn.in_transaction:
            conn.commit()
        ok, code, error = _send_one(row, private_key)
        after = now_str()
        attempts = int(row.get("attempts") or 0) + 1
        if ok:
            conn.execute(
                """UPDATE web_push_deliveries
                   SET status='sent',attempts=?,last_error=NULL,
                       next_attempt_at=NULL,sent_at=?,updated_at=?
                   WHERE id=?""",
                (attempts, after, after, row["id"]),
            )
            conn.execute(
                """UPDATE web_push_subscriptions
                   SET failure_count=0,last_error=NULL,last_success_at=?,updated_at=?
                   WHERE id=?""",
                (after, after, row["subscription_id"]),
            )
            conn.commit()
            sent += 1
            continue

        permanent = code in {404, 410}
        if permanent:
            conn.execute(
                """UPDATE web_push_subscriptions
                   SET enabled=0,failure_count=failure_count+1,last_error=?,updated_at=?
                   WHERE id=?""",
                (error, after, row["subscription_id"]),
            )
            conn.execute(
                """UPDATE web_push_deliveries
                   SET status='dead',attempts=?,last_error=?,next_attempt_at=NULL,updated_at=?
                   WHERE id=?""",
                (attempts, error, after, row["id"]),
            )
            conn.commit()
            disabled += 1
            failed += 1
            continue

        delay = 30 if attempts <= 1 else 120 if attempts == 2 else 600 if attempts == 3 else 3600
        import datetime as _dt
        next_at = (
            _dt.datetime.strptime(after, "%Y-%m-%d %H:%M:%S") + _dt.timedelta(seconds=delay)
        ).strftime("%Y-%m-%d %H:%M:%S")
        status = "dead" if attempts >= 5 else "retry"
        conn.execute(
            """UPDATE web_push_deliveries
               SET status=?,attempts=?,last_error=?,next_attempt_at=?,updated_at=?
               WHERE id=?""",
            (status, attempts, error, None if status == "dead" else next_at, after, row["id"]),
        )
        conn.execute(
            """UPDATE web_push_subscriptions
               SET failure_count=failure_count+1,last_error=?,updated_at=?
               WHERE id=?""",
            (error, after, row["subscription_id"]),
        )
        conn.commit()
        failed += 1

    return {
        "enabled": True,
        "configured": True,
        "considered": len(rows),
        "sent": sent,
        "failed": failed,
        "disabled_subscriptions": disabled,
    }


def _should_run_supply_reconcile(*, force: bool | None) -> bool:
    global _last_supply_reconcile_monotonic
    if force is True or force is None:
        return True
    now_mono = time.monotonic()
    with _supply_reconcile_lock:
        if (
            _last_supply_reconcile_monotonic <= 0.0
            or (now_mono - _last_supply_reconcile_monotonic) >= SUPPLY_RECONCILE_INTERVAL_SECONDS
        ):
            _last_supply_reconcile_monotonic = now_mono
            return True
    return False


def run_once(*, force_supply_reconcile: bool | None = None) -> dict[str, Any]:
    run_supply = _should_run_supply_reconcile(force=force_supply_reconcile)
    conn = get_conn()
    try:
        if run_supply:
            try:
                supply_alerts = SUPPLY_ALERTS.reconcile(
                    conn, auto_recover=True, defer_source_roi=True
                )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                supply_alerts = {
                    "version": getattr(SUPPLY_ALERTS, "VERSION", None),
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            supply_history = (supply_alerts or {}).get("history") or {
                "phase": "SLO-06",
                "ok": False,
                "error": "history_result_missing",
            }
        else:
            supply_alerts = {"ok": True, "skipped": "throttled_interval"}
            supply_history = {"phase": "SLO-06", "ok": True, "skipped": "throttled_interval"}
        reconcile = reconcile_sources(conn, queue=True)
        conn.commit()
        delivery = send_pending(conn)
        conn.commit()
        # Test alerts are one-shot sources. Their durable delivery history remains.
        conn.execute(
            """UPDATE web_push_alert_state
               SET active=0,resolved_at=COALESCE(resolved_at,?),last_seen_at=?
               WHERE category='test' AND active=1""",
            (now_str(), now_str()),
        )
        conn.commit()
        return {"supply_alerts": supply_alerts, "supply_history": supply_history, "reconcile": reconcile, "delivery": delivery}
    finally:
        conn.close()


def status(conn) -> dict[str, Any]:
    subscription_counts = dict(
        conn.execute(
            """SELECT COUNT(*) total,
                      SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) enabled
               FROM web_push_subscriptions"""
        ).fetchone()
    )
    active_counts = {
        r["category"]: r["n"]
        for r in conn.execute(
            """SELECT category,COUNT(*) n FROM web_push_alert_state
               WHERE active=1 GROUP BY category"""
        )
    }
    pending = conn.execute(
        "SELECT COUNT(*) n FROM web_push_deliveries WHERE status IN ('pending','retry')"
    ).fetchone()["n"]
    try:
        pkey = public_key() if ENABLED else None
        key_error = None
    except Exception as exc:
        pkey = None
        key_error = str(exc)
    return {
        "enabled": ENABLED,
        "configured": bool(pkey),
        "public_key": pkey,
        "key_error": key_error,
        "subscriptions": {
            "total": int(subscription_counts.get("total") or 0),
            "enabled": int(subscription_counts.get("enabled") or 0),
        },
        "active": active_counts,
        "pending_deliveries": int(pending or 0),
        "interval_seconds": INTERVAL_SECONDS,
        "phase1_categories": ["approval", "needs_human", "p1"],
        "supply_human_push_kinds": sorted(SUPPLY_NOTIFICATION_PUSH),
    }


def _loop() -> None:
    import release_drain as DRAIN
    # First pass establishes a baseline before a device subscribes, preventing
    # an opt-in from replaying all historical open work as fresh notifications.
    while not _stop.is_set():
        try:
            DRAIN.run("crm", lambda: run_once(force_supply_reconcile=False))
        except Exception as exc:
            print(f"[web-push] worker error: {type(exc).__name__}: {exc}")
        _stop.wait(INTERVAL_SECONDS)


def start() -> None:
    global _thread
    if not ENABLED:
        return
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="crm-web-push", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    thread = _thread
    if thread and thread.is_alive():
        thread.join(timeout=2)
