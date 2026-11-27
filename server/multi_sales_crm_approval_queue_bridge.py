"""Bridge existing CRM handoff verification into isolated account scheduler.

The verifier is the existing M663 read-only approval source, not a caller
supplied 'approved=True' flag. Production send remains disabled by consumer.
"""
from __future__ import annotations
from pathlib import Path
import multi_sales_mail_hub_handoff_m663 as HANDOFF
import multi_sales_account_mail_scheduler as SCHED

class ApprovalBridgeError(RuntimeError):pass

def current_approval(crm_database:Path,spec):
    """Return callback that re-checks CRM approval on enqueue AND dispatch."""
    def verify(account_id,owner_user_id,email_id,approved_hash,send_at_beijing):
        if account_id!=spec.account_id or owner_user_id!=spec.owner_user_id:
            return False
        try:
            evidence=HANDOFF.verify_readonly(Path(crm_database),spec,email_id,
                                             approved_hash,send_at_beijing)
        except (HANDOFF.HandoffProofError,ValueError,OSError):
            return False
        return (evidence.get("ok") is True
                and evidence.get("account_id")==spec.account_id
                and evidence.get("owner_user_id")==spec.owner_user_id
                and evidence.get("email_id")==email_id
                and evidence.get("approved_hash")==approved_hash
                and evidence.get("send_at_beijing")==send_at_beijing)
    return verify

def enqueue_from_crm(crm_database:Path,spec,*,email_id:str,approved_hash:str,
                     send_at_beijing:str):
    return SCHED.enqueue_verified(spec.queue_path,slot=spec.slot,
        email_id=email_id,account_id=spec.account_id,
        owner_user_id=spec.owner_user_id,sender=spec.sender,
        approved_hash=approved_hash,send_at_beijing=send_at_beijing,
        approval_check=current_approval(crm_database,spec))

def dispatch_account_due(crm_database:Path,spec,*,now_due_check,transport,limit=20):
    return SCHED.dispatch_due(spec.queue_path,account_id=spec.account_id,
        owner_user_id=spec.owner_user_id,sender=spec.sender,
        approval_check=current_approval(crm_database,spec),
        now_due_check=now_due_check,transport=transport,limit=limit)
