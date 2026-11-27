"""P1-04 conservative sample logistics tracking for CRM V3 Opportunities.

A sent email acknowledging a sample request only creates a tracking record. It never
means that a sample exists, was packed, shipped, or delivered. Shipment/delivery must
be explicitly recorded from real operational evidence.
"""
from __future__ import annotations

import datetime
from typing import Any

from db import IdGen, now_str
import opportunity_service as OPS
import opportunity_task_service as OTS
import services as SV


VERSION = "opportunity-sample-tracking-v1"
_ACTIVE_PRETRIAL_TASKS = {
    "opportunity_wait_reply",
}


def _dt(value: Any) -> datetime.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except ValueError:
        return None


def _row(conn, sample_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM opportunity_samples WHERE id=?", (sample_id,)
    ).fetchone()
    if not row:
        raise ValueError(f"sample {sample_id} not found")
    return dict(row)


def list_for_opportunity(conn, opportunity_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        """SELECT * FROM opportunity_samples WHERE opportunity_id=?
           ORDER BY created_at,id""",
        (opportunity_id,),
    ).fetchall()]


def ensure_from_request(
    conn,
    *,
    opportunity_id: str,
    source_task_id: str,
    source_event_id: str | None,
    product_codes: list[str],
    details_missing: bool,
    actor: str = "opportunity_signal",
) -> dict[str, Any]:
    """Create/reuse sample-request trackers from a real sent commercial response."""
    opp = OPS.get_opportunity(conn, opportunity_id)
    products = list(dict.fromkeys(
        str(x or "").strip() for x in product_codes if str(x or "").strip()
    ))
    if not products:
        return {
            "created": [], "reused": [], "status": "blocked",
            "reason": "sample_request_missing_product_scope",
        }
    target_status = (
        "awaiting_details" if details_missing else "awaiting_shipment_confirmation"
    )
    created: list[str] = []
    reused: list[str] = []
    for product in products:
        existing = conn.execute(
            """SELECT id,status FROM opportunity_samples
               WHERE source_task_id=? AND product_code=? LIMIT 1""",
            (source_task_id, product),
        ).fetchone()
        if existing:
            reused.append(existing["id"])
            continue
        now = now_str()
        sid = IdGen(conn, "opportunity_samples", "SMP").next()
        conn.execute(
            """INSERT INTO opportunity_samples(
                 id,opportunity_id,customer_id,source_task_id,source_event_id,
                 product_code,status,note,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                sid, opportunity_id, opp["customer_id"], source_task_id,
                source_event_id, product, target_status,
                "客户已提出样品请求；仅建立跟踪，不代表样品可用、已安排或已寄出。",
                now, now,
            ),
        )
        SV.log_change(
            conn, "opportunity_samples", sid, "status", None, target_status,
            reason=(
                f"{VERSION}：真实客户索样流程已产生外发回复，仅创建样品跟踪；"
                "必须等待真实物流/人工确认后才能标记 shipped"
            ),
            actor=actor,
        )
        created.append(sid)
    return {
        "created": created,
        "reused": reused,
        "status": target_status,
        "details_missing": bool(details_missing),
        "creates_outbox": False,
        "marks_shipped": False,
    }


def record_shipment(
    conn,
    sample_id: str,
    *,
    courier: str | None,
    tracking_no: str | None,
    shipped_at: str,
    shipping_details: str | None = None,
    requested_qty: str | None = None,
    actor: str = "web",
) -> dict[str, Any]:
    sample = _row(conn, sample_id)
    if sample["status"] in {"cancelled", "completed"}:
        raise ValueError(f"sample {sample_id} is {sample['status']}")
    shipped = _dt(shipped_at)
    if not shipped:
        raise ValueError("shipped_at must be a reliable timestamp")
    courier = str(courier or "").strip() or None
    tracking_no = str(tracking_no or "").strip() or None
    if not courier and not tracking_no:
        raise ValueError("shipment requires courier or tracking_no evidence")
    old = sample["status"]
    now = now_str()
    conn.execute(
        """UPDATE opportunity_samples SET status='shipped',courier=?,tracking_no=?,
           shipped_at=?,shipping_details=COALESCE(?,shipping_details),
           requested_qty=COALESCE(?,requested_qty),updated_at=? WHERE id=?""",
        (
            courier, tracking_no, shipped.strftime("%Y-%m-%d %H:%M:%S"),
            shipping_details, requested_qty, now, sample_id,
        ),
    )
    SV.log_change(
        conn, "opportunity_samples", sample_id, "status", old, "shipped",
        reason=f"{VERSION}：根据真实物流/人工确认记录样品寄出", actor=actor,
    )
    return _row(conn, sample_id)


def _close_wait_tasks(conn, opportunity_id: str, *, reason: str, actor: str) -> list[str]:
    rows = conn.execute(
        """SELECT id,task_type,status FROM tasks WHERE opportunity_id=? AND status='open'
           AND task_type='opportunity_wait_reply'""",
        (opportunity_id,),
    ).fetchall()
    closed: list[str] = []
    now = now_str()
    for row in rows:
        conn.execute(
            """UPDATE tasks SET status='done',processing_state='done',done_at=?,updated_at=?,
               claimed_by=NULL,claimed_at=NULL,lease_until=NULL WHERE id=? AND status='open'""",
            (now, now, row["id"]),
        )
        SV.log_change(
            conn, "tasks", row["id"], "status", "open", "done",
            reason=reason, actor=actor,
        )
        closed.append(row["id"])
    return closed


def record_delivery(
    conn,
    sample_id: str,
    *,
    delivered_at: str,
    feedback_after_days: int = 7,
    actor: str = "web",
) -> dict[str, Any]:
    sample = _row(conn, sample_id)
    if sample["status"] not in {"shipped", "delivered", "feedback_due"}:
        raise ValueError("sample must have real shipped evidence before delivery can be recorded")
    delivered = _dt(delivered_at)
    if not delivered:
        raise ValueError("delivered_at must be a reliable timestamp")
    shipped = _dt(sample.get("shipped_at"))
    if shipped and delivered < shipped:
        raise ValueError("delivered_at cannot be earlier than shipped_at")
    due = delivered + datetime.timedelta(days=max(1, int(feedback_after_days or 7)))
    due = due.replace(hour=10, minute=0, second=0, microsecond=0)
    due_s = due.strftime("%Y-%m-%d %H:%M:%S")
    old = sample["status"]
    now = now_str()
    conn.execute(
        """UPDATE opportunity_samples SET status='delivered',delivered_at=?,
           feedback_due_at=?,updated_at=? WHERE id=?""",
        (delivered.strftime("%Y-%m-%d %H:%M:%S"), due_s, now, sample_id),
    )
    if old != "delivered":
        SV.log_change(
            conn, "opportunity_samples", sample_id, "status", old, "delivered",
            reason=f"{VERSION}：根据真实送达证据记录样品已送达", actor=actor,
        )

    opportunity_id = sample["opportunity_id"]
    remaining = conn.execute(
        """SELECT COUNT(*) FROM opportunity_samples
           WHERE opportunity_id=? AND status NOT IN ('delivered','feedback_due','completed','cancelled')""",
        (opportunity_id,),
    ).fetchone()[0]
    if remaining:
        return {
            "sample": _row(conn, sample_id),
            "all_active_samples_delivered": False,
            "opportunity_advanced": False,
            "next": None,
        }

    closed = _close_wait_tasks(
        conn, opportunity_id,
        reason=f"{VERSION}：样品已真实送达，旧等待回复节点被物流事实取代",
        actor=actor,
    )
    opp = OPS.get_opportunity(conn, opportunity_id)
    advanced = False
    if opp["stage"] in {"qualified", "quote_sample"}:
        opp = OPS.update_opportunity(
            conn, opportunity_id,
            {"stage":"trial", "next_action_at":due_s},
            actor="opportunity_sample",
            reason=f"{VERSION}：所有活动样品均有真实送达证据，进入客户测试阶段",
        )
        advanced = True
    next_item = OTS.materialize_opportunity(
        conn, opportunity_id, actor="opportunity_sample"
    )
    return {
        "sample": _row(conn, sample_id),
        "all_active_samples_delivered": True,
        "opportunity_advanced": advanced,
        "opportunity_stage": opp["stage"],
        "feedback_due_at": due_s,
        "closed_wait_task_ids": closed,
        "next": next_item,
    }


def complete_feedback(
    conn, sample_id: str, *, note: str | None = None, actor: str = "web",
) -> dict[str, Any]:
    sample = _row(conn, sample_id)
    if sample["status"] not in {"delivered", "feedback_due"}:
        raise ValueError("sample feedback can only be completed after delivery")
    old = sample["status"]
    now = now_str()
    conn.execute(
        """UPDATE opportunity_samples SET status='completed',completed_at=?,
           note=COALESCE(?,note),updated_at=? WHERE id=?""",
        (now, note, now, sample_id),
    )
    SV.log_change(
        conn, "opportunity_samples", sample_id, "status", old, "completed",
        reason=f"{VERSION}：已记录样品反馈处理完成；不自动推断测试成功/失败", actor=actor,
    )
    rows = conn.execute(
        """SELECT id FROM tasks WHERE opportunity_id=? AND status='open'
           AND task_type='opportunity_trial_feedback'""",
        (sample["opportunity_id"],),
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE tasks SET status='done',processing_state='done',done_at=?,updated_at=?,
               claimed_by=NULL,claimed_at=NULL,lease_until=NULL WHERE id=? AND status='open'""",
            (now, now, row["id"]),
        )
        SV.log_change(
            conn, "tasks", row["id"], "status", "open", "done",
            reason=(
                f"{VERSION}：用户已明确记录样品反馈处理完成，关闭对应测试反馈提醒；"
                "不自动推断测试成功/失败或修改商机阶段"
            ),
            actor=actor,
        )
    return _row(conn, sample_id)
