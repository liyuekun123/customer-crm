"""Auto-seed manual LinkedIn outreach tasks for verified named buyers without email.

Bridges procurement contact discovery with the existing AI LinkedIn preparation
pipeline (`linkedin_outreach_service.py` + `task_work_service.py`).

Safety & task-board hygiene:
- Only seeds corroborated real-person contacts (procurement / supply chain /
  R&D / owner / management) with a verified `linkedin.com/in/` profile URL and
  no usable direct buyer email on the customer.
- Deduplicates against any existing LinkedIn task or outbound LinkedIn event on
  the same customer.
- Caps open auto-seeded LinkedIn tasks per owner so the human action queue stays
  focused and high-signal.
- Never sends LinkedIn requests or messages automatically; created tasks enter
  `task_type='linkedin_manual'` so `linkedin_outreach_service.prepare_task()`
  generates research-grounded connection notes & follow-up copy for human use.
"""
from __future__ import annotations

import re
from typing import Any

import company_runtime_scope as SCOPE
import procurement_email_pattern_qev_service as PQ
import quickemailverification_service as QEV
import services as SV
from db import IdGen, get_conn, now_str

VERSION = "procurement-linkedin-handoff-v1"
HANDOFF_MARKER = "【采购背调自动转LinkedIn】"
MAX_OPEN_AUTO_LINKEDIN_PER_OWNER = 8

_LINKEDIN_IN_RE = re.compile(r"https?://(?:[A-Za-z0-9-]+\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+/?", re.I)

_TERMINAL_CUSTOMER_STATUSES = frozenset({
    "已排除", "已拒绝", "禁联", "停止联系", "暂停开发", "无效客户", "退订",
})


def extract_linkedin_profile_url(text: str | None) -> str | None:
    m = _LINKEDIN_IN_RE.search(str(text or ""))
    if not m:
        return None
    return m.group(0).rstrip(".,;:，。；：）)")


def _has_verified_direct_buyer_email(contacts: list[dict[str, Any]]) -> bool:
    for c in contacts:
        if c.get("is_do_not_send"):
            continue
        email = QEV.normalize(c.get("email"))
        if not email or "@" not in email:
            continue
        local = email.split("@", 1)[0]
        if PQ._is_generic_local_part(local):
            continue
        if str(c.get("verify_result") or "") in {"退信", "无MX", "语法非法", "封禁"}:
            continue
        rank = PQ._role_rank(c)
        if rank is not None and rank <= 2:  # 采购 / 供应链 / 技术研发
            return True
    return False


def _has_existing_linkedin_activity(conn, customer_id: str) -> bool:
    t = conn.execute(
        """SELECT 1 FROM tasks
            WHERE customer_id = ?
              AND (LOWER(COALESCE(task_type, '')) = 'linkedin_manual'
                   OR LOWER(COALESCE(inferred_task_type, '')) = 'linkedin_manual'
                   OR LOWER(COALESCE(action, '')) LIKE '%linkedin%'
                   OR COALESCE(note, '') LIKE ?)
            LIMIT 1""",
        (customer_id, f"%{HANDOFF_MARKER}%"),
    ).fetchone()
    if t:
        return True
    try:
        ev = conn.execute(
            """SELECT 1 FROM events
                WHERE customer_id = ?
                  AND LOWER(COALESCE(channel, '')) = 'linkedin'
                LIMIT 1""",
            (customer_id,),
        ).fetchone()
        if ev:
            return True
    except Exception:
        pass
    return False


def _open_auto_linkedin_count(conn, owner_user_id: str | None) -> int:
    if owner_user_id:
        row = conn.execute(
            """SELECT COUNT(*) FROM tasks
                WHERE status = 'open'
                  AND COALESCE(assigned_user_id, '') = ?
                  AND (LOWER(COALESCE(task_type, '')) = 'linkedin_manual'
                       OR COALESCE(note, '') LIKE ?)""",
            (owner_user_id, f"%{HANDOFF_MARKER}%"),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT COUNT(*) FROM tasks
                WHERE status = 'open'
                  AND COALESCE(assigned_user_id, '') = ''
                  AND (LOWER(COALESCE(task_type, '')) = 'linkedin_manual'
                       OR COALESCE(note, '') LIKE ?)""",
            (f"%{HANDOFF_MARKER}%",),
        ).fetchone()
    return int(row[0] or 0) if row else 0


def find_candidates(
    conn,
    *,
    customer_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Read-only scan of verified named LinkedIn procurement/R&D leads ready for handoff."""
    where = ["COALESCE(cu.excluded, 0) = 0"]
    params: list[Any] = []
    if customer_id:
        where.append("cu.id = ?")
        params.append(customer_id)

    customers = [dict(r) for r in conn.execute(
        f"""SELECT cu.id, cu.name, cu.domain, cu.country, cu.priority, cu.status, cu.owner_user_id
              FROM customers cu
             WHERE {' AND '.join(where)}
               AND EXISTS (
                   SELECT 1 FROM contacts c
                    WHERE c.customer_id = cu.id
                      AND COALESCE(TRIM(c.email), '') = ''
                      AND COALESCE(TRIM(c.name), '') <> ''
                      AND COALESCE(c.is_do_not_send, 0) = 0
                      AND LOWER(COALESCE(c.notes, '')) LIKE '%linkedin.com/in/%'
               )
             ORDER BY
               CASE COALESCE(cu.priority, '')
                 WHEN 'A' THEN 0 WHEN 'B' THEN 1 WHEN 'C' THEN 2 ELSE 3 END,
               cu.id""",
        tuple(params),
    ).fetchall()]

    out: list[dict[str, Any]] = []
    for cust in customers:
        if str(cust.get("status") or "").strip() in _TERMINAL_CUSTOMER_STATUSES:
            continue
        if _has_existing_linkedin_activity(conn, cust["id"]):
            continue
        contacts = [dict(r) for r in conn.execute(
            "SELECT * FROM contacts WHERE customer_id = ? ORDER BY id",
            (cust["id"],),
        ).fetchall()]
        if _has_verified_direct_buyer_email(contacts):
            continue

        ranked = []
        for c in contacts:
            if QEV.normalize(c.get("email")) or c.get("is_do_not_send"):
                continue
            if PQ.parse_person_name(c.get("name")) is None:
                continue
            rank = PQ._role_rank(c)
            if rank is None or rank > 4:
                continue
            li_url = extract_linkedin_profile_url(c.get("notes"))
            if not li_url:
                continue
            ranked.append((rank, c, li_url))
        if not ranked:
            continue
        ranked.sort(key=lambda x: (x[0], str(x[1].get("id") or "")))
        best_rank, best_contact, best_url = ranked[0]
        out.append({
            "customer_id": cust["id"],
            "customer_name": cust["name"],
            "country": cust.get("country") or "",
            "priority": cust.get("priority") or "B",
            "owner_user_id": cust.get("owner_user_id"),
            "contact_id": best_contact["id"],
            "contact_name": best_contact["name"],
            "role_class": best_contact.get("role_class") or "",
            "role": best_contact.get("role") or "",
            "role_rank": best_rank,
            "linkedin_url": best_url,
            "contact_notes": str(best_contact.get("notes") or "")[:600],
        })
        if len(out) >= limit:
            break
    return out


def seed_tasks(
    conn,
    *,
    limit: int = 3,
    customer_id: str | None = None,
    max_open_per_owner: int = MAX_OPEN_AUTO_LINKEDIN_PER_OWNER,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create deduplicated, rate-capped `linkedin_manual` tasks for named buyers."""
    candidates = find_candidates(conn, customer_id=customer_id, limit=max(limit * 4, 20))
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "eligible": len(candidates),
            "candidates": candidates[:limit],
            "created": 0,
            "sent": False,
        }

    created: list[dict[str, Any]] = []
    skipped_cap = 0
    owner_counts: dict[str, int] = {}
    stamp = now_str()
    due = stamp[:16]
    idgen = IdGen(conn, "tasks", "TSK")

    for cand in candidates:
        if len(created) >= max(0, int(limit)):
            break
        owner = cand.get("owner_user_id") or ""
        if owner not in owner_counts:
            owner_counts[owner] = _open_auto_linkedin_count(conn, owner or None)
        if owner_counts[owner] >= max_open_per_owner:
            skipped_cap += 1
            continue

        role_label = str(cand.get("role") or cand.get("role_class") or "决策人").strip()
        action = (
            f"LinkedIn 建联 {cand['customer_name']} {role_label} "
            f"{cand['contact_name']}（无公开直联邮箱，转领英开发）"
        )
        note = "\n".join([
            f"{HANDOFF_MARKER}{stamp}",
            f"联系人：{cand['contact_name']} ({cand['contact_id']})",
            f"职位：{role_label}（分类：{cand.get('role_class') or '未分类'}）",
            f"LinkedIn：{cand['linkedin_url']}",
            f"来源摘要：{cand['contact_notes']}",
            "说明：该客户当前无已核实直联采购邮箱，已自动创建 LinkedIn 人工建联待办，由 LinkedIn AI 准备器自动补齐在职核验、连接邀请备注与通过后消息。",
        ])
        tid = idgen.next()
        conn.execute(
            """INSERT INTO tasks (
                   id, customer_id, action, due_date, kind, priority, note, status,
                   created_at, updated_at, task_type, inferred_task_type,
                   inference_source, inference_confidence, processing_state,
                   next_worker_at, assigned_user_id
               ) VALUES (?,?,?,?,?,?,?,'open',?,?,?,?,?,0.98,'idle',?,?)""",
            (
                tid,
                cand["customer_id"],
                action,
                due,
                "action",
                cand["priority"] or "B",
                note,
                stamp,
                stamp,
                "linkedin_manual",
                "linkedin_manual",
                "procurement_linkedin_handoff",
                due,
                cand.get("owner_user_id"),
            ),
        )
        SV.log_change(
            conn, "tasks", tid, "status", None, "open",
            reason=f"具名无邮箱采购/技术联系人({cand['contact_name']})自动转LinkedIn人工建联待办",
            actor="procurement_linkedin_handoff",
        )
        owner_counts[owner] += 1
        created.append({
            "task_id": tid,
            "customer_id": cand["customer_id"],
            "customer_name": cand["customer_name"],
            "contact_id": cand["contact_id"],
            "contact_name": cand["contact_name"],
            "linkedin_url": cand["linkedin_url"],
        })

    return {
        "ok": True,
        "version": VERSION,
        "created": len(created),
        "tasks": created,
        "skipped_owner_cap": skipped_cap,
        "sent": False,
        "approved": False,
    }


def run_batch(*, limit: int = 3, conn_factory=None) -> dict[str, Any]:
    if SCOPE.active_company() != "LANJING" and conn_factory is None:
        return {"ok": True, "skipped": "not_lanjing", "created": 0, "sent": False}
    open_conn = conn_factory or get_conn
    conn = open_conn()
    try:
        res = seed_tasks(conn, limit=limit)
        conn.commit()
        return res
    finally:
        conn.close()
