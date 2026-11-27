"""Owner-scoped, read-only commissioning dossier for any active sales employee.

The endpoint never enables SMTP, employee access, mailbox identity, queues,
or release switches; every release requires separately authorized work.
"""
from __future__ import annotations

import os
import sqlite3

import multi_sales_personal_mail_readiness_m642 as BASE

FLAGS=(
    "CRM_PERSONAL_APPROVAL_RELEASE_ENABLED",
    "CRM_PERSONAL_HANDOFF_PREPARE_ENABLED",
    "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
    "CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED",
    "CRM_PERSONAL_RECEIPT_POLL_ENABLED",
)


def inspect(conn:sqlite3.Connection,actor:str,account_id:str,*,health=None)->dict:
    # This function authenticates its exact owner before reading counts.
    before=BASE.status(conn,actor,account_id,health=health)
    # The underlying owner-scoped mailbox/signature validator already checks
    # the signed employee and exact account. Do not special-case Iris; that
    # made the shared Tools -> Email Signature page fail for future employees.
    checks=[dict(x) for x in before["blockers"]]
    flags={name:os.environ.get(name)=="1" for name in FLAGS}
    for name,active in flags.items():
        if not active:
            checks.append({"code":"flag_disabled:"+name,
                           "message":"Personal mail release switch remains disabled"})
    signed=conn.execute("""SELECT status FROM crm_users WHERE id=?""",(actor,)).fetchone()
    if not signed or signed[0]!="active":
        checks.append({"code":"staff_not_active","message":"Personal sales account is not active"})
    try:
        rows=conn.execute("""SELECT h.state,COUNT(*) AS n
               FROM personal_email_handoff_intents h
               WHERE h.sales_owner_user_id=? AND h.mailbox_account_id=?
               GROUP BY h.state""",(actor,account_id)).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):raise
        rows=[]
        checks.append({"code":"personal_handoff_schema_missing",
                       "message":"Personal mail handoff schema not installed"})
    handoff={r["state"]:r["n"] for r in rows}
    pending=sum(handoff.get(s,0) for s in ("in_flight","accepted",
        "needs_reconcile","cancel_requested","delivery_unknown"))
    ready=bool(before["ready_for_external_delivery"] and not checks
               and flags["CRM_PERSONAL_RECEIPT_POLL_ENABLED"])
    # Intentionally never return raw signatures, mailbox credentials,
    # customer identifiers or remote queue results in this dossier.
    return {"ok":True,"account_id":account_id,
        "mailbox_address":before["mailbox_address"],
        "signature_configured":before["signature_configured"],
        "signature_version":before["signature_version"],
        "identity_verified":before["identity_verified"],
        "bridge_identity_confirmed":before["bridge_identity_confirmed"],
        "bridge_outbound_enabled":before["bridge_outbound_enabled"],
        "transport_ready":before["mailbox_transport_ready"],
        "release_switches":flags,"handoff_by_state":handoff,
        "reconcile_candidates":pending,"personal_outbox_by_status":before["outbox_by_status"],
        "blockers":checks,"ready_for_external_delivery":ready,
        "can_approve":bool(ready and before["can_approve"]),
        "can_schedule":bool(ready and before["can_schedule"]),
        "can_send":False,
        "read_only":not ready,"scope":"signed_employee_own_mailbox",
        "dispatch_attempted":False}
