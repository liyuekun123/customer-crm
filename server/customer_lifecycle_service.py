"""Canonical customer lifecycle projection.

The legacy Chinese customers.status remains intact for UI/backward
compatibility.  lifecycle_state is the deterministic canonical state used by
workers and future UI/API migrations.
"""
from __future__ import annotations

import datetime
from typing import Any

from db import get_conn, now_str
import services as SV

VERSION = "customer-lifecycle-v1"
STATES = (
    "prospect",
    "research",
    "ready_for_outreach",
    "awaiting_approval",
    "scheduled",
    "contacted",
    "waiting_reply",
    "replied",
    "active_opportunity",
    "low_frequency",
    "paused",
    "stopped",
    "do_not_contact",
)
_STATE_SET = set(STATES)

_RESEARCH_STATUSES = {"待背调", "背调中"}
_READY_STATUSES = {"背调完成，待发送确认"}
_CONTACTED_STATUSES = {"已发邮件", "已发WhatsApp", "已双渠道发送"}
_HARD_STOP = {"不再开发": "stopped", "无效联系人": "do_not_contact"}
_ACTIVE_OPP_STAGES = {"qualified", "quote_sample", "trial", "negotiating", "won"}
_AUTO_OUTREACH_BLOCKED = {"paused", "stopped", "do_not_contact", "low_frequency"}


def is_soft_intake_technical_hold(customer: dict[str, Any]) -> bool:
    """New-CRM-intake research hold is NOT a customer opt-out.

    This narrowly identifies the one system-created temporary hold; it never
    treats a genuine customer refusal, unsubscribe, merged account or
    manually disabled customer as research-only.
    """
    import manual_owner_intake_exclusion as INTAKE
    import re
    notes=str(customer.get("notes") or "")
    explicit_optout=bool(re.search(
        r"(?i)\b(?:unsubscribe|opt[ -]?out|do[ -]?not[ -]?contact|"
        r"do[ -]?not[ -]?email|never[ -]?contact)\b|"
        r"退订|拒收|客户拒绝联系|请勿联系|不要联系|不得联系|拒绝开发",notes))
    return bool(
        int(customer.get("excluded") or 0)==1
        and customer.get("exclude_reason")==INTAKE.SOFT_INTAKE_REASON
        and customer.get("source_primary")=="Customer Intake"
        and customer.get("status")=="待背调"
        and not customer.get("merged_into")
        and not (customer.get("stop_reason") or "").strip()
        and not (customer.get("stop_note") or "").strip()
        and not explicit_optout
    )


def automatic_outreach_guard(conn, customer_id: str, *, repository=None) -> dict[str, Any]:
    """Fail closed for proactive automatic draft creation.

    low_frequency is intentionally blocked here: its due review may run through
    the Task Worker, but it must not jump directly back into proactive outreach.
    """
    projected = classify_customer(conn, customer_id, repository=repository)
    state = projected.get("state")
    row=_read(conn, repository,
        "SELECT excluded,exclude_reason,source_primary,status,merged_into,"
        " stop_reason,stop_note,notes FROM customers WHERE id=?",(customer_id,)
    ).fetchone()
    temporary_hold=is_soft_intake_technical_hold(dict(row)) if row else False
    # The research projection must never accidentally unblock autonomous
    # messages while the company-level intake hold is still in place.
    blocked = state in _AUTO_OUTREACH_BLOCKED or bool(row and row["excluded"])
    reason_map = {
        "paused": "lifecycle_paused",
        "stopped": "lifecycle_stopped",
        "do_not_contact": "lifecycle_do_not_contact",
        "low_frequency": "lifecycle_low_frequency_requires_review",
    }
    return {
        **projected,
        "allowed": not blocked,
        "blocked": ("intake_technical_hold_requires_owner_release"
                    if temporary_hold else reason_map.get(state)
                    if state in _AUTO_OUTREACH_BLOCKED else
                    "customer_excluded" if blocked else None),
        "purpose": "automatic_proactive_outreach",
    }



def _read(conn, repository, sql, args):
    if repository is not None:
        from postgres_recovery_lifecycle import LifecycleReadPort
        if type(repository) is not LifecycleReadPort or repository.conn is not conn:
            raise PermissionError("Isolated lifecycle read required")
        return repository.execute(sql,args)
    return conn.execute(sql,args)


def _exists(conn, sql: str, args: tuple, *, repository=None) -> bool:
    return _read(conn,repository,sql,args).fetchone() is not None


def _dt(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except (TypeError, ValueError):
        return None


def _latest_reliable_reply(conn, customer_id: str, *, repository=None) -> dict[str, Any] | None:
    row = _read(conn, repository,
        """SELECT id,occurred_at_bj,channel,event_type
           FROM events
           WHERE customer_id=?
             AND direction IN ('in','inbound')
             AND event_type IN (
               '客户回复','reply','inbound_reply','email_reply','whatsapp_reply'
             )
             AND COALESCE(occurred_at_bj,'')<>''
           ORDER BY occurred_at_bj DESC,id DESC
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return dict(row) if row else None


def _latest_pause_anchor(conn, customer_id: str, *, repository=None) -> dict[str, Any] | None:
    row = _read(conn, repository,
        """SELECT changed_at,reason
           FROM change_log
           WHERE entity='customers' AND entity_id=?
             AND field='status' AND new_value='暂停'
             AND COALESCE(changed_at,'')<>''
           ORDER BY changed_at DESC,id DESC
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return dict(row) if row else None


def _latest_low_frequency_anchor(conn, customer_id: str, *, repository=None) -> dict[str, Any] | None:
    row = _read(conn, repository,
        """SELECT id,created_at,trigger_at,updated_at,due_date
           FROM tasks
           WHERE customer_id=? AND status='open'
             AND task_type='low_frequency_review'
           ORDER BY COALESCE(created_at,trigger_at,updated_at,due_date) DESC,id DESC
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return dict(row) if row else None


def _reply_after_anchor(
    reply: dict[str, Any] | None,
    anchor_value: Any,
) -> bool:
    reply_at = _dt((reply or {}).get("occurred_at_bj"))
    anchor_at = _dt(anchor_value)
    return bool(reply_at and anchor_at and reply_at > anchor_at)


def classify_customer(conn, customer_id: str, *, repository=None) -> dict[str, Any]:
    row = _read(conn, repository, "SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not row:
        return {
            "customer_id": customer_id,
            "state": None,
            "reason": "customer_not_found",
            "source": VERSION,
            "evidence": {},
        }
    customer = dict(row)
    legacy = str(customer.get("status") or "").strip()
    evidence: dict[str, Any] = {"legacy_status": legacy}

    if customer.get("merged_into"):
        return {
            "customer_id": customer_id,
            "state": "stopped",
            "reason": "customer_merged",
            "source": VERSION,
            "evidence": {**evidence, "merged_into": customer.get("merged_into")},
        }
    if is_soft_intake_technical_hold(customer):
        return {
            "customer_id": customer_id,
            "state": "research",
            "reason": "temporary_intake_technical_hold",
            "source": VERSION,
            "evidence": {**evidence, "owner_admission_required": True},
        }
    if customer.get("excluded"):
        return {
            "customer_id": customer_id,
            "state": "do_not_contact",
            "reason": "customer_excluded",
            "source": VERSION,
            "evidence": {**evidence, "exclude_reason": customer.get("exclude_reason")},
        }
    if legacy in _HARD_STOP:
        return {
            "customer_id": customer_id,
            "state": _HARD_STOP[legacy],
            "reason": "legacy_hard_stop",
            "source": VERSION,
            "evidence": evidence,
        }

    latest_reply = _latest_reliable_reply(conn, customer_id, repository=repository)
    if latest_reply:
        evidence["latest_reply_event_id"] = latest_reply.get("id")
        evidence["latest_reply_at"] = latest_reply.get("occurred_at_bj")

    low_frequency = _latest_low_frequency_anchor(conn, customer_id, repository=repository)
    if low_frequency:
        low_frequency_anchor = (
            low_frequency.get("created_at")
            or low_frequency.get("trigger_at")
            or low_frequency.get("updated_at")
            or low_frequency.get("due_date")
        )
        evidence["low_frequency_task_id"] = low_frequency.get("id")
        evidence["low_frequency_anchor"] = low_frequency_anchor
        if not _reply_after_anchor(latest_reply, low_frequency_anchor):
            return {
                "customer_id": customer_id,
                "state": "low_frequency",
                "reason": "open_low_frequency_review",
                "source": VERSION,
                "evidence": evidence,
            }
        evidence["low_frequency_awakened_by_reply"] = True

    if legacy == "暂停":
        pause_anchor = _latest_pause_anchor(conn, customer_id, repository=repository)
        evidence["pause_anchor"] = (
            pause_anchor.get("changed_at") if pause_anchor else None
        )
        if not pause_anchor or not _reply_after_anchor(
            latest_reply, pause_anchor.get("changed_at")
        ):
            return {
                "customer_id": customer_id,
                "state": "paused",
                "reason": "legacy_paused",
                "source": VERSION,
                "evidence": evidence,
            }
        evidence["pause_awakened_by_reply"] = True

    active_opp = _read(conn, repository,
        """SELECT id,stage FROM sales_opportunities
           WHERE customer_id=? AND stage IN ('qualified','quote_sample','trial','negotiating','won')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if active_opp or legacy == "样品/报价中":
        return {
            "customer_id": customer_id,
            "state": "active_opportunity",
            "reason": "active_sales_opportunity" if active_opp else "legacy_quote_sample",
            "source": VERSION,
            "evidence": {
                **evidence,
                "opportunity_id": active_opp["id"] if active_opp else None,
                "opportunity_stage": active_opp["stage"] if active_opp else None,
            },
        }

    sent_outbound_exists = _exists(
        conn,
        """SELECT 1 FROM events
           WHERE customer_id=? AND direction IN ('out','outbound')
             AND COALESCE(occurred_at_bj,'')<>'' LIMIT 1""",
        (customer_id,), repository=repository,
    ) or _exists(
        conn,
        """SELECT 1 FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed') LIMIT 1""",
        (customer_id,), repository=repository,
    ) or _exists(
        conn,
        """SELECT 1 FROM whatsapp_outbox
           WHERE customer_id=? AND status='sent' LIMIT 1""",
        (customer_id,), repository=repository,
    )
    evidence["sent_outbound_exists"] = bool(sent_outbound_exists)

    pending_email = _read(conn, repository,
        """SELECT id FROM email_outbox
           WHERE customer_id=? AND approval_status='awaiting_approval'
             AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()
    pending_wa = _read(conn, repository,
        """SELECT id FROM whatsapp_outbox
           WHERE customer_id=? AND approval_status='awaiting_approval'
             AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if pending_email or pending_wa or (legacy == "待审批" and not sent_outbound_exists):
        return {
            "customer_id": customer_id,
            "state": "awaiting_approval",
            "reason": "pending_approval_outbox" if pending_email or pending_wa else "legacy_awaiting_approval",
            "source": VERSION,
            "evidence": {
                **evidence,
                "email_outbox_id": pending_email["id"] if pending_email else None,
                "whatsapp_outbox_id": pending_wa["id"] if pending_wa else None,
            },
        }

    scheduled_email = _read(conn, repository,
        """SELECT id,status FROM email_outbox
           WHERE customer_id=? AND status IN ('approved','scheduled','sending')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()
    scheduled_wa = _read(conn, repository,
        """SELECT id,status FROM whatsapp_outbox
           WHERE customer_id=? AND status IN ('approved','scheduled','sending','awaiting_confirmation')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if scheduled_email or scheduled_wa:
        return {
            "customer_id": customer_id,
            "state": "scheduled",
            "reason": "active_outbound_dispatch",
            "source": VERSION,
            "evidence": {
                **evidence,
                "email_outbox_id": scheduled_email["id"] if scheduled_email else None,
                "whatsapp_outbox_id": scheduled_wa["id"] if scheduled_wa else None,
            },
        }

    if legacy == "已回复" or latest_reply:
        return {
            "customer_id": customer_id,
            "state": "replied",
            "reason": "customer_reply_exists",
            "source": VERSION,
            "evidence": evidence,
        }

    waiting = _exists(
        conn,
        """SELECT 1 FROM tasks
           WHERE customer_id=? AND status='open'
             AND (
               task_type IN ('waiting_reply','no_reply_followup')
               OR inferred_task_type IN ('waiting_reply','no_reply_followup')
             )
           LIMIT 1""",
        (customer_id,), repository=repository,
    )
    if waiting:
        return {
            "customer_id": customer_id,
            "state": "waiting_reply",
            "reason": "open_waiting_reply_task",
            "source": VERSION,
            "evidence": evidence,
        }
    if legacy in _CONTACTED_STATUSES or sent_outbound_exists or customer.get("last_touch_at"):
        return {
            "customer_id": customer_id,
            "state": "contacted",
            "reason": "legacy_contacted_or_last_touch",
            "source": VERSION,
            "evidence": evidence,
        }

    if legacy in _READY_STATUSES:
        return {
            "customer_id": customer_id,
            "state": "ready_for_outreach",
            "reason": "legacy_ready_for_outreach",
            "source": VERSION,
            "evidence": evidence,
        }
    if legacy in _RESEARCH_STATUSES:
        return {
            "customer_id": customer_id,
            "state": "research",
            "reason": "legacy_research",
            "source": VERSION,
            "evidence": evidence,
        }
    return {
        "customer_id": customer_id,
        "state": "prospect",
        "reason": "default_prospect",
        "source": VERSION,
        "evidence": evidence,
    }


def reconcile_customer(conn, customer_id: str, *, actor: str = "lifecycle_worker") -> dict[str, Any]:
    projected = classify_customer(conn, customer_id)
    state = projected.get("state")
    if state not in _STATE_SET:
        return {**projected, "changed": False}
    row = conn.execute(
        """SELECT lifecycle_state,lifecycle_source,lifecycle_updated_at,
                  excluded,merged_into FROM customers WHERE id=?""",
        (customer_id,),
    ).fetchone()
    if not row:
        return {**projected, "changed": False}
    old = str(row["lifecycle_state"] or "").strip() or None
    if (not row["excluded"] and not row["merged_into"]
            and state in {"stopped","do_not_contact"}
            and old not in {"stopped","do_not_contact"}):
        # Never silently close an open account from inferred lifecycle data.
        # The owner may explicitly close it via the human-reviewed UI instead.
        return {**projected,"changed":False,
                "needs_human_closure_approval":True,"old_state":old}
    if old == state and str(row["lifecycle_source"] or "") == VERSION:
        return {**projected, "changed": False}

    stamp = now_str()
    conn.execute(
        """UPDATE customers
           SET lifecycle_state=?,lifecycle_source=?,lifecycle_updated_at=?
           WHERE id=?""",
        (state, VERSION, stamp, customer_id),
    )
    SV.log_change(
        conn,
        "customers",
        customer_id,
        "lifecycle_state",
        old,
        state,
        reason=f"{VERSION}: {projected.get('reason')}",
        actor=actor,
    )
    return {**projected, "changed": True, "old_state": old}


def reconcile_all(conn, *, limit: int = 2000, actor: str = "lifecycle_worker") -> dict[str, Any]:
    ids = [
        str(r["id"]) for r in conn.execute(
            "SELECT id FROM customers ORDER BY id LIMIT ?",
            (max(1, min(int(limit or 2000), 10000)),),
        )
    ]
    changed = []
    counts = {state: 0 for state in STATES}
    for customer_id in ids:
        out = reconcile_customer(conn, customer_id, actor=actor)
        state = out.get("state")
        if state in counts:
            counts[state] += 1
        if out.get("changed"):
            changed.append({
                "customer_id": customer_id,
                "old_state": out.get("old_state"),
                "state": state,
                "reason": out.get("reason"),
            })
    return {
        "version": VERSION,
        "checked": len(ids),
        "changed_count": len(changed),
        "counts": counts,
        "changed": changed,
    }


def preview(limit: int = 2000) -> dict[str, Any]:
    conn = get_conn()
    try:
        ids = [
            str(r["id"]) for r in conn.execute(
                "SELECT id FROM customers ORDER BY id LIMIT ?",
                (max(1, min(int(limit or 2000), 10000)),),
            )
        ]
        counts = {state: 0 for state in STATES}
        changes = []
        for customer_id in ids:
            out = classify_customer(conn, customer_id)
            state = out.get("state")
            if state in counts:
                counts[state] += 1
            old_row = conn.execute(
                "SELECT lifecycle_state FROM customers WHERE id=?", (customer_id,)
            ).fetchone()
            old = str(old_row["lifecycle_state"] or "").strip() if old_row else ""
            if old != str(state or ""):
                changes.append({
                    "customer_id": customer_id,
                    "old_state": old or None,
                    "state": state,
                    "reason": out.get("reason"),
                })
        return {
            "version": VERSION,
            "read_only": True,
            "checked": len(ids),
            "would_change": len(changes),
            "counts": counts,
            "changes": changes,
        }
    finally:
        conn.close()
