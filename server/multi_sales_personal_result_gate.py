"""Fail-closed personal-mail result evidence gate before CRM business mutation."""
from __future__ import annotations

class PersonalResultError(ValueError):pass

def verified_personal_result(row,receipt):
    if not receipt.get("ok") or not receipt.get("found"):
        raise PersonalResultError("No authenticated personal mailbox job")
    job=receipt.get("job")
    if not isinstance(job,dict) or job.get("ok") is not True:
        raise PersonalResultError("Missing signed personal job")
    email_id=str(row.get("id") or "")
    if not email_id or receipt.get("email_id")!=email_id or job.get("external_id")!=email_id:
        raise PersonalResultError("External ID mismatch")
    expected=str(row.get("approved_content_hash") or "")
    if (not expected or expected!=str(row.get("content_hash") or "")
        or job.get("request_hash")!=expected):
        raise PersonalResultError("Approved immutable content hash mismatch")
    if not row.get("mailbox_account_id") or not row.get("sales_owner_user_id"):
        raise PersonalResultError("No personal mailbox owner")
    if row.get("transport_job_account_id") not in (None,row["mailbox_account_id"]):
        raise PersonalResultError("Job account changed")
    status=str(job.get("status") or "")
    if status not in ("scheduled","pending","sending","sent","sent_archive_failed",
                      "failed","cancelled","delivery_unconfirmed"):
        raise PersonalResultError("Unknown job status")
    if status in ("sent","sent_archive_failed"):
        if job.get("smtp_status") not in ("sent","partial") or not job.get("smtp_message_id") or not job.get("sent_at"):
            raise PersonalResultError("SMTP acceptance evidence incomplete")
        if status=="sent" and job.get("archive_status")!="archived":
            raise PersonalResultError("Sent archive not confirmed")
        if status=="sent_archive_failed" and job.get("archive_status")!="failed":
            raise PersonalResultError("Archive failure not confirmed")
    if status in ("failed","cancelled") and job.get("smtp_status") in ("sent","partial"):
        raise PersonalResultError("Contradictory SMTP evidence")
    return dict(job)
