"""Cleanup outbound residue for terminal lifecycle customers.

Safe boundary:
- draft / awaiting_approval are purely local and may be cancelled deterministically.
- approved / scheduled / sending / awaiting_confirmation are never pretended
  cancelled here; they are marked needs_attention and surfaced for explicit
  transport-aware reconciliation.
- sent/cancelled history is untouched.
"""
from __future__ import annotations

from typing import Any

from db import get_conn, now_str
import customer_lifecycle_service as CLS
import notification_service as NS
import reply_draft_context_guard as RDG
import services as SV

VERSION = "terminal-outbound-cleanup-v1"
_LOCAL_CANCELLABLE = {"draft", "awaiting_approval"}
_REMOTE_OR_ACTIVE = {"approved", "scheduled", "sending", "awaiting_confirmation"}
_TERMINAL_STATES = {"paused", "stopped", "do_not_contact"}


def _terminal_customers(conn) -> dict[str, str]:
    """Classify current facts instead of trusting a possibly stale projection."""
    out: dict[str, str] = {}
    ids = [
        str(r["id"])
        for r in conn.execute("SELECT id FROM customers ORDER BY id").fetchall()
    ]
    for customer_id in ids:
        state = CLS.classify_customer(conn, customer_id).get("state")
        if state in _TERMINAL_STATES:
            out[customer_id] = str(state)
    return out


def preview(conn=None) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    try:
        terminal = _terminal_customers(conn)
        terminal_ids = set(terminal)
        email = []
        whatsapp = []
        if terminal_ids:
            qs = ",".join("?" for _ in terminal_ids)
            email = [
                dict(r) for r in conn.execute(
                    f"""SELECT eo.id,eo.customer_id,eo.task_id,eo.status,
                               eo.approval_status,eo.to_addr,eo.send_at_beijing,
                               c.name,c.lifecycle_state
                        FROM email_outbox eo
                        JOIN customers c ON c.id=eo.customer_id
                        WHERE eo.customer_id IN ({qs})
                          AND eo.status IN (
                            'draft','awaiting_approval','approved','scheduled','sending'
                          )
                        ORDER BY eo.updated_at,eo.id""",
                    tuple(sorted(terminal_ids)),
                ).fetchall()
            ]
            whatsapp = [
                dict(r) for r in conn.execute(
                    f"""SELECT wo.id,wo.customer_id,wo.task_id,wo.status,
                               wo.approval_status,wo.phone_e164,wo.send_at_beijing,
                               c.name,c.lifecycle_state
                        FROM whatsapp_outbox wo
                        JOIN customers c ON c.id=wo.customer_id
                        WHERE wo.customer_id IN ({qs})
                          AND wo.status IN (
                            'draft','awaiting_approval','approved','scheduled',
                            'sending','awaiting_confirmation'
                          )
                        ORDER BY wo.updated_at,wo.id""",
                    tuple(sorted(terminal_ids)),
                ).fetchall()
            ]
            for row in email:
                row["lifecycle_state"] = terminal[row["customer_id"]]
            for row in whatsapp:
                row["lifecycle_state"] = terminal[row["customer_id"]]
        return {
            "version": VERSION,
            "read_only": True,
            "terminal_customers": len(terminal_ids),
            "email": email,
            "whatsapp": whatsapp,
            "counts": {
                "email_local_cancellable": sum(
                    1 for x in email if x["status"] in _LOCAL_CANCELLABLE
                ),
                "email_attention": sum(
                    1 for x in email if x["status"] in _REMOTE_OR_ACTIVE
                ),
                "whatsapp_local_cancellable": sum(
                    1 for x in whatsapp if x["status"] in _LOCAL_CANCELLABLE
                ),
                "whatsapp_attention": sum(
                    1 for x in whatsapp if x["status"] in _REMOTE_OR_ACTIVE
                ),
            },
        }
    finally:
        if own:
            conn.close()


def _attention(
    conn,
    *,
    table: str,
    outbox: dict[str, Any],
    channel: str,
) -> None:
    state = outbox["lifecycle_state"]
    reason = (
        f"客户 lifecycle={state}，但 {channel} 待发记录 {outbox['id']} "
        f"仍处于 {outbox['status']}；不能仅修改 CRM 状态假装已取消。"
    )
    conn.execute(
        f"""UPDATE {table}
            SET needs_attention=1,error=?,updated_at=?
            WHERE id=?""",
        (reason, now_str(), outbox["id"]),
    )
    NS.upsert_notification(
        conn,
        dedupe_key=f"terminal-outbound:{channel.lower()}:{outbox['id']}",
        kind="terminal_outbound_attention",
        severity="error",
        title=f"终态客户仍有活跃 {channel} 待发任务",
        body=reason,
        customer_id=outbox["customer_id"],
        outbox_id=outbox["id"] if channel == "Email" else None,
    )


def reconcile(conn=None) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    try:
        plan = preview(conn)
        result = {
            "version": VERSION,
            "email_cancelled": [],
            "whatsapp_cancelled": [],
            "needs_attention": [],
        }

        for row in plan["email"]:
            status = str(row.get("status") or "")
            if status in _LOCAL_CANCELLABLE:
                RDG._cancel_local_email(
                    conn,
                    row,
                    (
                        f"客户 lifecycle={row['lifecycle_state']}；"
                        "终态清理自动撤销未批准 Email 草稿"
                    ),
                )
                NS.resolve_notification(
                    conn, f"terminal-outbound:email:{row['id']}"
                )
                result["email_cancelled"].append(row["id"])
            elif status in _REMOTE_OR_ACTIVE:
                _attention(
                    conn,
                    table="email_outbox",
                    outbox=row,
                    channel="Email",
                )
                result["needs_attention"].append(f"email:{row['id']}")

        for row in plan["whatsapp"]:
            status = str(row.get("status") or "")
            if status in _LOCAL_CANCELLABLE:
                RDG._cancel_local_whatsapp(
                    conn,
                    row,
                    (
                        f"客户 lifecycle={row['lifecycle_state']}；"
                        "终态清理自动撤销未批准 WhatsApp 草稿"
                    ),
                )
                NS.resolve_notification(
                    conn, f"terminal-outbound:whatsapp:{row['id']}"
                )
                result["whatsapp_cancelled"].append(row["id"])
            elif status in _REMOTE_OR_ACTIVE:
                _attention(
                    conn,
                    table="whatsapp_outbox",
                    outbox=row,
                    channel="WhatsApp",
                )
                result["needs_attention"].append(f"whatsapp:{row['id']}")

        result["cancelled_count"] = (
            len(result["email_cancelled"]) + len(result["whatsapp_cancelled"])
        )
        result["attention_count"] = len(result["needs_attention"])
        if own:
            conn.commit()
        return result
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()
