"""Trusted execution-time identity carried *outside* untrusted model context.

Scopes are entered by CRM backend routes/workers only after an authoritative
mailbox/owner check. ContextVar isolation prevents concurrent web requests or
background threads from inheriting another person's attribution. This is an
execution provenance record, not a provider invoice or IMAP server signature.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import re

_current=ContextVar("crm_verified_provider_execution",default=None)
_TRIGGERS=frozenset({
    "authenticated_manual_reply",
    "authenticated_employee_reply",
    "background_reply_worker",
    "background_clarification_worker",
    "inquiry_intake_workflow",
})
_USER=re.compile(r"^usr_[a-zA-Z0-9_-]{2,120}$")
_TASKS={
    "authenticated_manual_reply":"analyze_customer_reply_v1",
    "authenticated_employee_reply":"analyze_customer_reply_v1",
    "background_reply_worker":"analyze_customer_reply_v1",
    "background_clarification_worker":"analyze_customer_reply_v1",
    "inquiry_intake_workflow":"classify_inbound_inquiry_v1",
}


@contextmanager
def source(*,actor_user_id,trigger,inbound_id,mailbox_account_id=None):
    if (not isinstance(actor_user_id,str) or
        not _USER.fullmatch(actor_user_id) or
        trigger not in _TRIGGERS or
        not isinstance(inbound_id,str) or
        not re.fullmatch(r"INB-[a-zA-Z0-9_-]{1,100}",inbound_id)):
        raise ValueError("Provider attribution needs verified backend identity")
    account=(str(mailbox_account_id) if mailbox_account_id else None)
    value={"version":"m709-v1",
           "status":"backend_verified_at_invocation",
           "actor_user_id":actor_user_id,
           "trigger":trigger,
           "inbound_id":inbound_id,
           "mailbox_account_id":account}
    token=_current.set(value)
    try:
        yield
    finally:
        _current.reset(token)


def audit_value(context,*,task_name=None):
    """Never trust user/model-supplied actor fields in a provider context."""
    scope=_current.get()
    supplied=str(context.get("inbound_id") or
                (context.get("inbound") or {}).get("id") or "")
    if not scope:
        return {"version":"m709-v1","status":"unattributed",
                "reason":"no_authenticated_execution_scope"}
    if not supplied or supplied!=scope["inbound_id"]:
        return {"version":"m709-v1","status":"unattributed",
                "reason":"input_inbound_not_matching_scope"}
    if task_name is not None and task_name!=_TASKS[scope["trigger"]]:
        return {"version":"m709-v1","status":"unattributed",
                "reason":"provider_task_not_matching_execution_scope"}
    return dict(scope)
