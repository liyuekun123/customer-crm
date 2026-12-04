"""Account-bound, read-only CRM approval proof for Lanjing employee mailboxes.

Validate an *actual persisted* CRM approval, frozen employee sender, exact
content bytes and source-bound RFC reply fields. A browser-provided approved
flag, a 64-char string or a queue row alone proves nothing.

All callers fail closed and this module never sends or modifies email/CRM.
"""
from __future__ import annotations

import json
import sqlite3
import sqlite_connection_policy as SQLITE
import stat
from contextlib import closing
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

import email_outbox_service as EOS
import email_engagement_service as ENG
import multi_sales_mailbox as MAIL
import multi_sales_attachment_receipt_m643 as ATTACHMENT_RECEIPT

IRIS="iris@lanjingchemical.com"
EMPLOYEE_WORKER_PORTS=frozenset((4193,*range(4200,4216)))


class ApprovalProofError(ValueError):pass


def _list(value):
    if isinstance(value,list):return value
    try:result=json.loads(value or "[]")
    except (ValueError,TypeError) as exc:raise ApprovalProofError("Invalid approved list") from exc
    if not isinstance(result,list):raise ApprovalProofError("Approved data is not a list")
    return result


def verify(conn:sqlite3.Connection,request:dict,*,mode:str,
           worker_sender:str|None=None,worker_endpoint:str|None=None):
    if mode not in {"send","schedule"} or request.get("approved") is not True:
        raise ApprovalProofError("Human approval and explicit dispatch mode required")
    email_id=request.get("external_id")
    if not isinstance(email_id,str) or not email_id.startswith("EML-"):
        raise ApprovalProofError("No CRM outbox external ID")
    rows=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchall()
    if len(rows)!=1:raise ApprovalProofError("CRM approved draft not found")
    row=dict(rows[0])
    import sales_recipient_policy as SALES_ROUTE
    if SALES_ROUTE.errors(conn,row):
        raise ApprovalProofError(SALES_ROUTE.MESSAGE)
    import qev_delivery_policy as QEV_DELIVERY
    qev_errors=QEV_DELIVERY.errors(conn,row)
    if qev_errors:raise ApprovalProofError("; ".join(qev_errors))
    if (row.get("status") not in {"approved","scheduled","sending"}
            or row.get("approval_status")!="approved"
            or row.get("review_held_at")
            or row.get("sent_at") or row.get("smtp_message_id")
            or not row.get("approved_at")
            or not row.get("approved_by_user_id")
            or row.get("approved_by_user_id")!=row.get("sales_owner_user_id")):
        raise ApprovalProofError("Current source draft lacks unrevoked personal approval")
    try:
        ENG.require_consistent(conn, row)
    except ENG.EngagementError as exc:
        raise ApprovalProofError("Tracking manifest differs from approved HTML") from exc
    digest=EOS.compute_content_hash(row)
    if (not row.get("content_hash") or row["content_hash"]!=digest
            or row.get("approved_content_hash")!=digest
            or request.get("request_hash")!=digest):
        raise ApprovalProofError("SMTP content is not the exact human-approved hash")
    try:account=MAIL.validate_outbox_account(conn,row)
    except MAIL.MailboxIdentityError as exc:
        raise ApprovalProofError("CRM account/owner/signature source check failed") from exc
    sender=str(account["address_normalized"] or "").strip().lower()
    try:
        endpoint=MAIL._endpoint(account.get("endpoint"),EMPLOYEE_WORKER_PORTS)
    except (MAIL.MailboxIdentityError,ValueError,TypeError) as exc:
        raise ApprovalProofError("No dedicated employee SMTP transport") from exc
    owner=conn.execute("SELECT username,role,status FROM crm_users WHERE id=?",
                       (row["sales_owner_user_id"],)).fetchone()
    unified=(endpoint=='http://127.0.0.1:4193')
    if (not owner or owner["status"]!="active"
            or owner["role"] not in (("admin","sales") if unified else ("sales",))
            or (not unified and
                str(owner["username"] or "").strip().lower()!=sender)
            or not sender.endswith("@lanjingchemical.com")
            or account["permission"]!="owner"
            or not account["binding_active"]
            or account["company_id"]!="LANJING"
            or account["channel"]!="email"):
        raise ApprovalProofError("Employee sender is not the authenticated owner")
    if request.get("expected_sender")!=sender:
        raise ApprovalProofError("Requested sender differs from the frozen employee mailbox")
    # The private worker additionally pins its own actual SMTP identity:
    # a signed CRM grant for one employee must never be replayed on another.
    if worker_sender is not None and worker_sender!=sender:
        raise ApprovalProofError("Worker SMTP sender does not match the approved account")
    if worker_endpoint is not None and worker_endpoint!=endpoint:
        raise ApprovalProofError("Worker endpoint differs from frozen email transport")
    customer=conn.execute("SELECT * FROM customers WHERE id=?",(row["customer_id"],)).fetchone()
    import email_country_policy_exception as COUNTRY_PREF
    country_only=bool(customer and customer["excluded"]
        and dict(customer).get("exclude_reason")==COUNTRY_PREF.EXCLUDED_COUNTRY_REASON
        and COUNTRY_PREF.eligibility(dict(customer)))
    if not customer or (customer["excluded"] and not country_only) or customer["merged_into"] or customer["status"] in (
            "暂停","无效联系人","不再开发"):
        raise ApprovalProofError("Customer is excluded, merged or paused after approval")
    if row.get("contact_id"):
        contact=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                             (row["contact_id"],row["customer_id"])).fetchone()
        if not contact or contact["is_do_not_send"] or contact["verify_result"] in (
                "退信","无MX","语法非法","封禁"):
            raise ApprovalProofError("Recipient contact is not valid for dispatch")
    if row.get("task_id"):
        task=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",
                          (row["task_id"],row["customer_id"])).fetchone()
        if not task or task["status"]!="open":
            raise ApprovalProofError("Task has been closed or reassigned")
    # No receipt in formal CRM => STILL fail-closed. The receipt must be
    # frozen in the same transaction as a future personal human approval.
    # Re-read its exact bytes at both queue and physical SMTP boundaries.
    if _list(row.get("attachments_json")):
        try:ATTACHMENT_RECEIPT.verify_at_dispatch(conn,row)
        except ATTACHMENT_RECEIPT.AttachmentReceiptError as exc:
            raise ApprovalProofError("Attachment binary version not bound to human approval") from exc
    fixed={"to":row.get("to_addr") or "", "cc":row.get("cc") or "",
         "subject":row.get("subject") or "", "body":row.get("body_text") or "",
         "html":row.get("body_html") or "",
         "in_reply_to":row.get("in_reply_to") or ""}
    for key,expected in fixed.items():
        if request.get(key,"")!=expected:
            raise ApprovalProofError("SMTP envelope, thread or body differs from approved CRM version")
    if _list(request.get("references"))!=_list(row.get("references_json")):
        raise ApprovalProofError("SMTP References differ from original approved reply")
    if _list(request.get("attachments"))!=_list(row.get("attachments_json")):
        raise ApprovalProofError("SMTP attachments differ from approved version")
    if mode=="schedule":
        # 4180 stores minute precision (YYYY-MM-DD HH:MM) while the 4193
        # isolated v2 queue freezes the same Beijing-local instant with
        # explicit :00 seconds. Never compare their string representations.
        # Reuse the strict shared no-timezone-conversion verifier: actual
        # changes, nonzero seconds, offsets and malformed times still fail.
        from multi_sales_step4_transport import same_beijing_instant
        if not same_beijing_instant(request.get("send_at_beijing"),
                                   row.get("send_at_beijing")):
            raise ApprovalProofError(
                "Scheduled timestamp differs from human-approved version")
    # Replies to a sent *introduction* legitimately have an outbound
    # parent, not an inbound buyer response. Verify unique immutable SMTP
    # Message-ID, recipient/contact/customer/owner and exact quoted source.
    # This same proof is rerun at the physical SMTP boundary.
    if (unified and not row.get('reply_to_inbound_id') and
            (row.get('in_reply_to') or _list(row.get('references_json')))):
        import multi_sales_sent_parent_proof as SENT_PARENT
        if not SENT_PARENT.exact_parent(conn,row):
            raise ApprovalProofError(
                'Reply does not match a verified outbound parent in the same sender thread')
    if row.get("reply_to_inbound_id"):
        import email_reply_all_recipients as REPLY_ALL
        inbound=conn.execute("SELECT * FROM email_inbound WHERE id=?",
                             (row["reply_to_inbound_id"],)).fetchone()
        if not inbound:raise ApprovalProofError("Missing direct parent inbound")
        parent=dict(inbound)
        if (parent.get("mailbox_account_id")!=row["mailbox_account_id"]
                or parent.get("customer_id")!=row["customer_id"]
                or parent.get("message_id")!=row.get("in_reply_to")
                or not REPLY_ALL.reply_to_addresses_match_parent(
                    parent, row.get("to_addr"), self_email=sender)):
            raise ApprovalProofError("Parent reply was received in another mailbox")
        # Ensure none of the Reply-All To recipients is blocked/bounced in contacts
        for addr in REPLY_ALL.parse_address_list(row.get("to_addr") or ""):
            bad = conn.execute(
                """SELECT 1 FROM contacts
                    WHERE customer_id=? AND lower(trim(email))=?
                      AND (is_do_not_send=1 OR verify_result IN ('退信','无MX','语法非法','封禁'))
                    LIMIT 1""",
                (row["customer_id"], addr),
            ).fetchone()
            if bad:
                raise ApprovalProofError("Recipient contact is not valid for dispatch")
        targets=_list(parent.get("to_json"))+_list(parent.get("cc_json"))
        actual={addr.casefold() for _,addr in getaddresses([str(x) for x in targets])}
        if sender not in actual:
            raise ApprovalProofError("Inbound parent did not address the employee mailbox")
    return {"ok":True,"email_id":email_id,"approved_content_hash":digest,
            "mailbox_account_id":row["mailbox_account_id"],
            "sender":sender,"worker_endpoint":endpoint,"mode":mode}


def verify_live(db_path:Path,request:dict,*,mode:str,
                worker_sender:str|None=None,worker_endpoint:str|None=None):
    try:
        with closing(SQLITE.read_only(db_path, timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return verify(conn,request,mode=mode,worker_sender=worker_sender,
                          worker_endpoint=worker_endpoint)
    except (sqlite3.Error,OSError) as exc:
        raise ApprovalProofError("Formal CRM approval record unavailable") from exc


def verify_physical_send(crm_db:Path,queue_db:Path,message:EmailMessage,*,employee_identity=None):
    """Last synchronous guard, including retries from the durable scheduler.

    A request-level check alone is insufficient: an old queued job can be
    dispatched long after a CRM approval has been revoked. Read both SQLite
    stores again *at the actual SMTP call*, with no mutable cached grant.
    """
    # Compatibility: Iris's already-running 4193 worker calls this with no
    # additional argument; its current physical proof remains byte-for-byte
    # equivalent. An *independent* future employee worker must explicitly
    # supply a frozen account identity and an activated isolated v2 queue.
    sender=IRIS
    endpoint="http://127.0.0.1:4193"
    if employee_identity is not None:
        import multi_sales_employee_transport_protocol as CONTROL
        import multi_sales_mail_hub_m658 as HUB
        import multi_sales_mail_hub_runtime_m659 as RUNTIME
        try:
            employee_identity.validate()
        except (CONTROL.ControlAuthError,AttributeError) as exc:
            raise ApprovalProofError("Independent employee SMTP identity invalid") from exc
        sender=employee_identity.sender
        endpoint=employee_identity.endpoint
        qpath=Path(queue_db).absolute()
        expected_slot=HUB._slot(employee_identity.mailbox_account_id,sender)
        if (qpath.name!=RUNTIME.QUEUE_FILE
                or qpath.parent.name!=expected_slot
                or qpath.parent.parent.name!=RUNTIME.ROOT_NAME
                or RUNTIME._unsafe_path(qpath)):
            raise ApprovalProofError("Employee queue not in isolated account storage")
        # The physical worker must never consume group-readable / symlinked
        # queue files or an attacker-controlled account directory.
        try:
            if (not qpath.is_file()
                    or stat.S_IMODE(qpath.stat().st_mode)&0o077
                    or any(not folder.is_dir()
                           or stat.S_IMODE(folder.stat().st_mode)&0o077
                           for folder in (qpath.parent,qpath.parent.parent))):
                raise ApprovalProofError("Employee private queue permissions unsafe")
        except OSError as exc:
            raise ApprovalProofError("Employee private queue unavailable") from exc
    mid=str(message.get("Message-ID") or "").strip()
    from_addrs=[addr.casefold() for _,addr in getaddresses(message.get_all("From",[]))]
    if not mid or from_addrs!=[sender]:
        raise ApprovalProofError("SMTP message has no durable ID or wrong sender")
    try:
        with closing(SQLITE.read_only(queue_db, timeout=5)) as q:
            q.row_factory=sqlite3.Row
            q.execute("PRAGMA query_only=ON")
            if employee_identity is not None:
                # The current m673 queue has a schema-level
                # CHECK(dispatch_enabled=0). It CANNOT pass this gate.
                # Activation requires a future audited per-account v2
                # migration, isolated real worker, and separate release.
                rows=q.execute("""SELECT slot,account_id,owner_user_id,
                        sender,dispatch_enabled,schema_version
                        FROM m673_queue_identity LIMIT 2""").fetchall()
                if (len(rows)!=1 or tuple(rows[0])!=(
                        expected_slot,employee_identity.mailbox_account_id,
                        employee_identity.owner_user_id,sender,1,2)):
                    raise ApprovalProofError(
                        "Employee private queue not independently commissioned")
            found=q.execute("""SELECT * FROM outbox
                WHERE smtp_message_id=? AND status='sending' LIMIT 2""",(mid,)).fetchall()
            if len(found)!=1:raise ApprovalProofError("No unique personal durable job in sending state")
            job=dict(found[0])
    except (sqlite3.Error,OSError) as exc:
        raise ApprovalProofError("Private durable outbox unavailable") from exc
    to_actual=[addr.casefold() for _,addr in getaddresses(message.get_all("To",[])) if addr]
    cc_actual=[addr.casefold() for _,addr in getaddresses(message.get_all("Cc",[])) if addr]
    to_job=[addr.casefold() for _,addr in getaddresses([job.get("to_addr") or ""]) if addr]
    cc_job=[addr.casefold() for _,addr in getaddresses([job.get("cc") or ""]) if addr]
    expected_subject=job.get("subject") or ""
    actual_subject=str(message.get("Subject") or "")
    subject_ok=(actual_subject==expected_subject)
    if not subject_ok and expected_subject:
        from email import policy as _email_policy
        from email.parser import BytesParser as _BytesParser
        _probe=EmailMessage()
        _probe["Subject"]=expected_subject
        _roundtripped=str(_BytesParser(policy=_email_policy.default).parsebytes(
            _probe.as_bytes(policy=_email_policy.SMTP)).get("Subject") or "")
        subject_ok=(actual_subject==_roundtripped)
    if (to_actual!=to_job or cc_actual!=cc_job
            or not subject_ok
            or str(message.get("In-Reply-To") or "")!=(job.get("in_reply_to") or "")):
        raise ApprovalProofError("SMTP MIME headers differ from stored personal job")
    references=_list(job.get("references_json"))
    if str(message.get("References") or "").strip()!=" ".join(references):
        raise ApprovalProofError("SMTP References differ from approved durable job")
    # Verify the *actual MIME content*, not only the durable queue's strings.
    # A queue row and an approved hash cannot validate a modified EmailMessage
    # unless the bytes about to reach smtp.sendmail are checked as well.
    plain=[p for p in message.walk() if p.get_content_type()=="text/plain"
           and p.get_content_disposition()!="attachment"]
    html=[p for p in message.walk() if p.get_content_type()=="text/html"
          and p.get_content_disposition()!="attachment"]
    expected_plain=EmailMessage()
    expected_plain.set_content(job.get("body") or "")
    # RFC 5322/SMTP serialization uses CRLF while the approved CRM body is
    # stored with LF. Normalize only transport newline encoding, not text,
    # whitespace, MIME part count or the frozen approval hash.
    def smtp_newlines(value):
        return value.replace('\r\n','\n')
    if len(plain)!=1 or smtp_newlines(plain[0].get_content())!=expected_plain.get_content():
        raise ApprovalProofError("SMTP MIME plaintext differs from approved queue")
    expected_html=job.get("html") or ""
    if expected_html:
        expected=EmailMessage();expected.set_content(expected_html,subtype="html")
        if len(html)!=1 or smtp_newlines(html[0].get_content())!=expected.get_content():
            raise ApprovalProofError("SMTP MIME HTML differs from approved queue")
    elif html:
        raise ApprovalProofError("Unexpected MIME HTML outside approved body")
    paths=_list(job.get("attachments"))
    payloads=[p for p in message.walk() if p.get_content_disposition()=="attachment"]
    if len(paths)!=len(payloads):
        raise ApprovalProofError("Actual SMTP attachment count differs from approved queue")
    for raw_path,part in zip(paths,payloads):
        source=Path(str(raw_path))
        # The original message builder uses Path.name as the attachment name.
        # Never silently permit a renamed MIME file or altered attachment.
        if (not source.is_file() or part.get_filename()!=source.name
                or part.get_payload(decode=True)!=source.read_bytes()):
            raise ApprovalProofError("SMTP attachment bytes differ from approved queue")
    if any(p.get_content_disposition() not in (None,"attachment")
           or (p.get_content_maintype()=="text" and p.get_content_type() not in
               ("text/plain","text/html")) for p in message.walk()):
        raise ApprovalProofError("SMTP MIME contains an unapproved inline part")
    outbound={"approved":True,"external_id":job.get("external_id"),
              "request_hash":job.get("request_hash"),
              "expected_sender":sender,"to":job.get("to_addr") or "",
              "cc":job.get("cc") or "","subject":job.get("subject") or "",
              "body":job.get("body") or "","html":job.get("html") or "",
              "attachments":_list(job.get("attachments")),
              "in_reply_to":job.get("in_reply_to") or "",
              "references":references,
              "send_at_beijing":job.get("send_at_cst") or ""}
    mode="schedule" if job.get("mode")=="scheduled" else "send"
    # Actual send remains separately gated by the worker's SMTP release.
    # This check does not enqueue or send any message.
    return verify_live(crm_db,outbound,mode=mode,
                       worker_sender=sender,worker_endpoint=endpoint)
