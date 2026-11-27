"""Objective sender-person attribution checks, not a writing-style gate.

Only an explicit first-person introduction claiming another *known employee*
is actionable. Mentions of colleagues, historical quotes and generic 'we'
are deliberately not classified as employee impersonation.
"""
from __future__ import annotations
import re


def wrong_employee_claim(body: str, expected_name: str,
                         known_names: tuple[str,...] = ("Alex Li","Iris")) -> bool:
    authored=str(body or "").split(
        "------------------ Original Message ------------------",1)[0]
    authored=re.split(r"(?im)^\s*Best regards,?\s*$",authored,maxsplit=1)[0]
    # Inspect the sender's own introduction; product paragraphs can mention
    # colleague names legitimately. Ignore complete quoted prior messages.
    intro="\n".join(authored.splitlines()[:14])[:1300]
    expected=str(expected_name or "").strip().casefold()
    for name in known_names:
        norm=str(name or "").strip().casefold()
        if not norm or norm==expected:
            continue
        first=norm.split()[0]
        if first==expected.split()[0]:
            continue
        variants={re.escape(name.strip()),re.escape(name.strip().split()[0])}
        for variant in variants:
            pattern=(
                r"(?im)^\s*(?:hi|hello|dear[^\n]*,)?\s*"
                r"(?:i\s+am|i'm|this\s+is|my\s+name\s+is)\s+"
                +variant+r"\b"
            )
            if re.search(pattern,intro):
                return True
    return False


def approval_errors(conn,row: dict) -> list[str]:
    if str(row.get("status") or "") not in (
            "draft","awaiting_approval","approved","scheduled","sending"):
        return []
    # Use the customer's true owner, not the UI account that happened to
    # render an unbound legacy row.
    owner=conn.execute(
        "SELECT owner_user_id FROM customers WHERE id=?",
        (row.get("customer_id"),)).fetchone()
    if not owner or not owner[0]:
        return ["发件人归属未明确；禁止审批或发送"]
    u=conn.execute(
        "SELECT display_name FROM crm_users WHERE id=?",(owner[0],)
    ).fetchone()
    if not u:
        return ["客户负责人已失效；禁止审批或发送"]
    names=tuple(x[0] for x in conn.execute(
        "SELECT display_name FROM crm_users WHERE status='active'"
    ) if x[0])
    if wrong_employee_claim(row.get("body_text") or "",u[0],names):
        return ["正文使用了其他员工的第一人称身份；请按客户归属重写并重新审核"]
    return []
