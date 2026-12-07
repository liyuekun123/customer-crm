"""Phase-9 semi-automatic follow-up generation.

Only due, open, unambiguous EMAIL follow-up tasks may reach the AI provider.
Safe output becomes a normal email_outbox.awaiting_approval row linked to the task.
Nothing in this module approves, schedules, sends SMTP, or sends WhatsApp.
"""
from __future__ import annotations

import contextlib
import datetime
import difflib
import hashlib
import json
import os
import re
import threading
from email.utils import getaddresses
from typing import Any

from db import IdGen, now_str
import approval_budget_service as ABS
import customer_lifecycle_service as CLS
import email_ai_provider as AIP
import email_ai_service as EAIS
import email_outbox_service as EOS
import email_attachment_service as EAS
import email_reply_builder as ERB
import services as SV
import luoke_business_context as LBC
import notification_service as NS
import opportunity_service as OPS
import followup_commercial_intent as COMMERCIAL_INTENT


_STOP_STATUSES = {"暂停", "无效联系人", "不再开发"}
_BAD_VERIFY = {"退信", "无MX", "语法非法", "封禁"}
_ACTIVE_OUTBOX = {"draft", "awaiting_approval", "approved", "scheduled", "sending"}
_MAX_OVERDUE_DAYS = max(1, int(os.environ.get("EMAIL_FOLLOWUP_MAX_OVERDUE_DAYS", "45")))
_EMAIL_RE = re.compile(r"(?:\bemail\b|e-mail|邮件|发信|邮件跟进)", re.I)
_WA_RE = re.compile(r"(?:whatsapp|\bwa\b|微信)", re.I)


class EmailFollowupError(RuntimeError):
    pass


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_TASKS: set[str] = set()


@contextlib.contextmanager
def _claim_inflight_task(task_id: str):
    key = str(task_id or "").strip()
    if not key:
        yield True
        return
    with _INFLIGHT_LOCK:
        if key in _INFLIGHT_TASKS:
            acquired = False
        else:
            _INFLIGHT_TASKS.add(key)
            acquired = True
    try:
        yield acquired
    finally:
        if acquired:
            with _INFLIGHT_LOCK:
                _INFLIGHT_TASKS.discard(key)


def _loads(value: Any) -> list[Any]:
    return EAIS._loads_list(value)


def _dt(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).strip()[:19])
    except ValueError:
        return None


def _json_hash(data: dict[str, Any]) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _body_core(value: Any) -> str:
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return ""
    text = re.split(
        r"\b(?:best regards|kind regards|regards)\b",
        text,
        maxsplit=1,
        flags=re.I,
    )[0]
    return re.sub(r"\s+", " ", text).strip().lower()


def _body_similarity(current: str, previous: str) -> float:
    current_core = _body_core(current)
    previous_core = _body_core(previous)
    if len(current_core) < 80 or len(previous_core) < 80:
        return 0.0
    return difflib.SequenceMatcher(None, current_core, previous_core).ratio()


def _mentioned_product_codes(body: str, products: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    upper = str(body or "").upper()
    for product in products:
        code = str(product.get("code") or "").strip()
        if not code:
            continue
        tokens = [code, *EAIS._aliases(product.get("aliases"))]
        if any(
            token and re.search(
                rf"(?<![A-Z0-9]){re.escape(str(token).upper())}(?![A-Z0-9])",
                upper,
            )
            for token in tokens
        ):
            found.append(code)
    return list(dict.fromkeys(found))


def _event_time(conn, event_id: str | None) -> str | None:
    if not event_id:
        return None
    row = conn.execute("SELECT occurred_at_bj FROM events WHERE id=?", (event_id,)).fetchone()
    return row["occurred_at_bj"] if row else None


def _anchor_at(conn, task: dict[str, Any]) -> str | None:
    vals = [
        str(x).strip()
        for x in (_event_time(conn, task.get("event_id")), task.get("created_at"))
        if x and _dt(x)
    ]
    return max(vals) if vals else None


def _has_real_reply_after(conn, customer_id: str, anchor_at: str | None,
                          mailbox_account_id: str | None = None) -> bool:
    """A personal sender only consumes replies in their own mailbox.

    Legacy unscoped cadence keeps its customer-wide stop rule. For personal
    mailboxes the inbound record is authoritative; an unattributed shared
    event must not impersonate an employee's private reply.
    """
    if not anchor_at:
        return True
    if mailbox_account_id:
        return bool(conn.execute(
            """SELECT 1 FROM email_inbound
               WHERE customer_id=? AND mailbox_account_id=?
                 AND kind='reply' AND match_status='applied'
                 AND COALESCE(received_at_bj,'')>?
               LIMIT 1""",
            (customer_id, mailbox_account_id, anchor_at),
        ).fetchone())
    event = conn.execute(
        """SELECT 1 FROM events
           WHERE customer_id=? AND direction='in' AND event_type='客户回复'
             AND COALESCE(occurred_at_bj,'')>?
           LIMIT 1""",
        (customer_id, anchor_at),
    ).fetchone()
    if event:
        return True
    inbound = conn.execute(
        """SELECT 1 FROM email_inbound
           WHERE customer_id=? AND kind='reply' AND match_status='applied'
             AND COALESCE(received_at_bj,'')>?
           LIMIT 1""",
        (customer_id, anchor_at),
    ).fetchone()
    return bool(inbound)


def _sendable_contacts(conn, customer_id: str) -> list[dict[str, Any]]:
    import email_bounce_service as EBS
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=? AND TRIM(COALESCE(email,''))<>''
               ORDER BY is_primary DESC,is_fallback DESC,id""",
            (customer_id,),
        )
    ]
    out = []
    for c in rows:
        email = str(c.get("email") or "").strip().lower()
        email_status = str(c.get("email_status") or "").strip().lower()
        if (c.get("is_do_not_send")
                or c.get("verify_result") in _BAD_VERIFY
                or email_status in {"bounce", "delivery_issue"}):
            continue
        if conn.execute(
            "SELECT 1 FROM events WHERE lower(COALESCE(bounce_addr,''))=? LIMIT 1",
            (email,),
        ).fetchone():
            continue
        if EBS.has_blocking_bounce(conn, email):
            continue
        out.append(c)
    return out


def _pick_contact(conn, customer_id: str, *, preserve_sent_thread=False) -> tuple[dict[str, Any] | None, str | None]:
    contacts = _sendable_contacts(conn, customer_id)
    if preserve_sent_thread:
        previous = conn.execute("""SELECT contact_id,to_addr FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
             AND trim(COALESCE(smtp_message_id,''))<>''
           ORDER BY sent_at DESC,id DESC LIMIT 1""",(customer_id,)).fetchone()
        if previous:
            import sales_recipient_policy as SALES_ROUTE
            if SALES_ROUTE.sales_address(conn,customer_id,previous["to_addr"]):
                # Never silently change a historical thread's recipient.
                # Route this cold cadence to contact research instead.
                return None,SALES_ROUTE.REASON
            for contact in contacts:
                if (contact['id'] == previous['contact_id'] or
                    contact['email'].strip().lower() == str(previous['to_addr'] or '').strip().lower()):
                    return contact,None
    # Do not choose unrelated recruitment/legal contacts for a NEW thread;
    # never apply this filter to an established, genuinely sent RFC thread.
    import lanjing_contact_priority as CONTACT_PRIORITY
    contacts=[c for c in contacts
              if CONTACT_PRIORITY.cold_referral_eligible(c)]
    # Original card provenance outranks subsequently scraped mailboxes.
    card_routes=[c for c in contacts if CONTACT_PRIORITY.original_material_route(conn,customer_id,c)]
    if card_routes:
        return min(card_routes,key=lambda c:(CONTACT_PRIORITY.priority(c)[0],not c.get("is_primary"),c["id"])),None
    # When there is NO established same-recipient SMTP thread, choose by
    # independently verified buyer role and actual replied-contact origin.
    # A guessed email local-part ("buyer@", "info@", etc.) is NOT evidence of
    # the employee's role. Preserve the owner-selected primary unless a
    # strictly stronger documented business correspondent exists.
    def documented_rank(c: dict) -> int | None:
        if (c.get("verify_result")!="通过"
                or c.get("email_mx")!=1
                or not c.get("verified_at")
                or c.get("is_do_not_send")):
            return None
        local=str(c.get("email") or "").split("@",1)[0].lower()
        # A shared sales@ address labelled 'Sales Manager' is still a
        # company sales inbox, not a named managerial purchasing route.
        if local in CONTACT_PRIORITY.GENERIC_INFO | CONTACT_PRIORITY.GENERIC_SALES:
            return None
        role=" ".join(str(c.get(k) or "") for k in ("role","role_class")).lower()
        replied=bool(str(c.get("source") or "").startswith(
            "LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:"))
        if re.search(r"purchas|procure|sourcing|buyer|采购",role):
            return 0 if replied else 1
        if re.search(r"commercial|coordinat|manager|director|decision|管理",role):
            return 2 if replied else 3
        if replied and c.get("name"):
            return 4
        if re.search(r"technical|research|r.?&.?d|工程|研发|技术",role):
            return 6
        return None
    eligible=[(documented_rank(c),c) for c in contacts]
    documented=[(rank,c) for rank,c in eligible if rank is not None]
    documented.sort(key=lambda item:(
        CONTACT_PRIORITY.priority(item[1])[0],item[0],
        str(item[1].get("email") or "")))
    if documented:
        strongest=documented[0]
        if (strongest[0] <= 4
                and (len(documented)==1 or
                     CONTACT_PRIORITY.priority(documented[1][1])[0]>
                     CONTACT_PRIORITY.priority(strongest[1])[0])):
            primaries=[c for c in contacts if c.get("is_primary")]
            current_rank=(CONTACT_PRIORITY.priority(primaries[0])[0]
                          if len(primaries)==1 else None)
            if (current_rank is None or
                    CONTACT_PRIORITY.priority(strongest[1])[0]<current_rank):
                return strongest[1],None
    # No existing thread: generic sales is NEVER preferred to an eligible
    # company info mailbox or a better documented named correspondent.
    # Owner-chosen named primaries remain eligible; no sender or draft mutation.
    primaries = [c for c in contacts if c.get("is_primary")]
    if len(primaries)==1:
        stronger=sorted(contacts,key=CONTACT_PRIORITY.priority)
        if (stronger and
                (str(stronger[0].get("source") or "").startswith(("Agent官网研究:","Public research:","External Agent API:public_procurement_research:","Prospect Discovery / company_"))
                 or (stronger[0].get("verify_result")=="通过" and stronger[0].get("verified_at"))) and
                CONTACT_PRIORITY.priority(stronger[0])[0] <
                CONTACT_PRIORITY.priority(primaries[0])[0]):
            return stronger[0],None
    if len(primaries) == 1:
        return primaries[0], None
    if len(primaries) > 1:
        return None, "ambiguous_primary_contact"
    fallbacks = [c for c in contacts if c.get("is_fallback")]
    if len(fallbacks) == 1:
        return fallbacks[0], None
    if len(fallbacks) > 1:
        return None, "ambiguous_fallback_contact"
    if len(contacts)>1:
        # Only resolve a tie among VERIFIED generic company mailboxes;
        # never treat buyer@ or a person's email local-part as role evidence.
        ordered=sorted(contacts,key=CONTACT_PRIORITY.priority)
        if (all(c["email"].partition("@")[0].lower() in
                CONTACT_PRIORITY.GENERIC_INFO | CONTACT_PRIORITY.GENERIC_SALES
                for c in contacts)
                and all(c.get("verify_result")=="通过" and
                        c.get("email_mx")==1 and c.get("verified_at")
                        for c in contacts)
                and CONTACT_PRIORITY.priority(ordered[0])[0] <
                    CONTACT_PRIORITY.priority(ordered[1])[0]):
            return ordered[0],None
    if len(contacts) == 1:
        return contacts[0], None
    if not contacts:
        return None, "no_sendable_email_contact"
    return None, "ambiguous_email_contact"


def _personal_event_scope(account_id: str | None) -> tuple[str,tuple]:
    """Restrict AI conversation evidence to the current employee's mailbox.

    Shared non-private business events remain visible; unattributed email and
    any WhatsApp events do not enter a native employee's email AI prompt.
    """
    if not account_id:
        return "",()
    return EAIS._event_mailbox_scope_clause("e"),(account_id,account_id)


def _latest_outbound(conn, customer_id: str,
                     mailbox_account_id: str | None = None) -> dict[str, Any] | None:
    scope,scope_args=_personal_event_scope(mailbox_account_id)
    row = conn.execute(
        """SELECT e.id,e.contact_id,e.occurred_at_bj,e.subject,e.summary,e.body,
                  e.related_products,e.message_id
           FROM events e
           WHERE e.customer_id=? AND e.direction='out' AND e.channel='email'
           """+scope+""" ORDER BY e.occurred_at_bj DESC,e.id DESC LIMIT 1""",
        (customer_id,*scope_args),
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["body"] = str(d.get("body") or "")
    d["summary"] = str(d.get("summary") or "")
    d["related_products"] = _loads(d.get("related_products"))
    return d


def _first_email_outbound(conn, customer_id: str,
                          mailbox_account_id: str | None = None) -> dict[str, Any] | None:
    scope,scope_args=_personal_event_scope(mailbox_account_id)
    row = conn.execute(
        """SELECT e.id,e.occurred_at_bj,e.subject,e.summary,e.body,
                  e.related_products,e.message_id
           FROM events e
           WHERE e.customer_id=? AND e.direction='out' AND e.channel='email'
           """+scope+""" ORDER BY e.occurred_at_bj ASC,e.id ASC LIMIT 1""",
        (customer_id,*scope_args),
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["body"] = str(d.get("body") or "")
    d["summary"] = str(d.get("summary") or "")
    d["related_products"] = _loads(d.get("related_products"))
    return d

def _is_no_reply_followup_task(task: dict[str, Any]) -> bool:
    task_type = str(task.get("task_type") or task.get("inferred_task_type") or "").strip()
    if task_type in {"no_reply_followup", "opportunity_contact_followup",
                     "opportunity_follow_quote_sample",
                     "lanjing_development_followup"}:
        return True
    text = " ".join([
        str(task.get("action") or ""),
        str(task.get("note") or ""),
    ]).lower()
    return any(token in text for token in (
        "若无回复", "如无回复", "无回复则", "未回复",
        "no reply", "no-reply",
    ))


def _linked_outbound_thread_parent(
    conn, task: dict[str, Any], contact: dict[str, Any],
    personal_sender: dict | None = None,
) -> dict[str, Any] | None:
    """Return the real linked outbound parent for a same-recipient follow-up.

    Prefer the task's explicit source event.  Cadence tasks created from transport
    history can legitimately lack event_id/source_event_id, so same-recipient
    no-reply follow-ups fall back to the latest real sent outbox.  Bounce recovery
    and first contact to a newly referred contact are always fresh messages.
    """
    action = str(task.get("action") or "")
    task_type = str(task.get("task_type") or task.get("inferred_task_type") or "")
    if "退信恢复" in action or task_type == "referral_followup":
        return None
    import multi_sales_email_policy as PERSON_POLICY
    if PERSON_POLICY.native_employee_drafts_enabled():
        owner = conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                             (task.get("customer_id"),)).fetchone()
        if owner and owner[0]:
            if not personal_sender:
                import multi_sales_mailbox as PERSON_MAIL
                try:
                    personal_sender=PERSON_POLICY.ai_sender_context(
                        conn,task["customer_id"])
                except PERSON_MAIL.MailboxIdentityError:
                    return None
            if not personal_sender or personal_sender.get("user_id")!=owner[0]:
                return None
    account=(personal_sender or {}).get("mailbox_account_id")
    # The old 4192 Alex sender used the same external mailbox but did not
    # freeze an internal mailbox ID. Include ONLY legacy Alex candidates;
    # all must pass verified_legacy_alex_source before being returned.
    import multi_sales_sent_parent_proof as SENT_PARENT
    legacy_alex=bool(account and SENT_PARENT.verified_current_alex_account(
        conn,(personal_sender or {}).get("user_id"),account))
    if legacy_alex:
        account_sql=(" AND (mailbox_account_id=? OR "
                     "(mailbox_account_id IS NULL AND "
                     "(sales_owner_user_id='usr_alex' OR sales_owner_user_id IS NULL)))")
    else:
        account_sql=" AND mailbox_account_id=?" if account else ""
    account_args=(account,) if account else ()
    def source_allowed(prior:dict)->bool:
        if not account:
            return True
        if prior.get("mailbox_account_id")==account:
            return prior.get("sales_owner_user_id")==personal_sender.get("user_id")
        return bool(legacy_alex and SENT_PARENT.verified_legacy_alex_source(
            conn,prior,customer_id=task.get("customer_id"),
            contact_id=str(contact.get("id") or ""),
            to_addr=str(contact.get("email") or ""),
            owner_user_id=personal_sender["user_id"],
            mailbox_account_id=account))
    from_name=(personal_sender or {}).get("sender_display_name") or "Alex Li"
    from_addr=(personal_sender or {}).get("sender_email") or LBC.COMPANY["sender_email"]
    target_email = str(contact.get("email") or "").strip()
    target_contact_id = str(contact.get("id") or "").strip()

    event_id = str(task.get("source_event_id") or task.get("event_id") or "").strip()
    if event_id:
        row = conn.execute(
            """SELECT id,customer_id,contact_id,channel,direction,occurred_at_bj,
                      subject,body,message_id
               FROM events WHERE id=? AND customer_id=? LIMIT 1""",
            (event_id, task.get("customer_id")),
        ).fetchone()
        if account and not row:
            return None
        if row:
            event = dict(row)
            if account and (
                    str(event.get("channel") or "").lower()!="email"
                    or str(event.get("direction") or "").lower() not in {"out","outbound"}
                    or not str(event.get("message_id") or "").strip()):
                # Exact native mailbox evidence is mandatory for an explicit
                # source. Do not fall back to an unrelated outgoing thread.
                return None
            event_contact_id = str(event.get("contact_id") or "").strip()
            if event_contact_id and target_contact_id and event_contact_id != target_contact_id:
                return None
            if (
                str(event.get("channel") or "").lower() == "email"
                and str(event.get("direction") or "").lower() in {"out", "outbound"}
            ):
                message_id = str(event.get("message_id") or "").strip()
                if message_id:
                    prior = conn.execute(
                        """SELECT * FROM email_outbox
                           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
                             AND (crm_event_id=? OR smtp_message_id=?)
                           """+account_sql+"""
                           ORDER BY COALESCE(sent_at,updated_at) DESC,id DESC LIMIT 1""",
                        (task.get("customer_id"), event_id, message_id,*account_args),
                    ).fetchone()
                    prior = dict(prior) if prior else {}
                    if account and (
                            not prior or prior.get("smtp_message_id")!=message_id
                            or not source_allowed(prior)
                            or target_email.lower() not in {
                                addr.strip().lower() for _,addr in getaddresses(
                                    [str(prior.get("to_addr") or "")])}):
                        return None
                    target = str(target_email or prior.get("to_addr") or "").strip()
                    return {
                        "message_id": message_id,
                        "references_json": prior.get("references_json") or "[]",
                        "from_name": from_name,
                        "from_addr": from_addr,
                        "to_json": json.dumps([target], ensure_ascii=False) if target else "[]",
                        "received_at_bj": event.get("occurred_at_bj"),
                        "subject": event.get("subject"),
                        "body_text": prior.get("body_text") or event.get("body") or "",
                        "body_html": prior.get("body_html"),
                    }

    if not _is_no_reply_followup_task(task):
        return None
    if not target_email and not target_contact_id:
        return None

    prior = conn.execute(
        """SELECT * FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
             AND TRIM(COALESCE(smtp_message_id,''))<>''
             """+account_sql+"""
             AND (
                  (?<>'' AND contact_id=?)
                  OR (?<>'' AND LOWER(TRIM(COALESCE(to_addr,'')))=LOWER(TRIM(?)))
             )
           ORDER BY COALESCE(sent_at,updated_at) DESC,id DESC LIMIT 1""",
        (
            task.get("customer_id"),*account_args,
            target_contact_id, target_contact_id,
            target_email, target_email,
        ),
    ).fetchone()
    if not prior:
        return None
    prior = dict(prior)
    if account and not source_allowed(prior):
        return None
    message_id = str(prior.get("smtp_message_id") or "").strip()
    if not message_id:
        return None
    target = str(target_email or prior.get("to_addr") or "").strip()
    return {
        "message_id": message_id,
        "references_json": prior.get("references_json") or "[]",
        "from_name": from_name,
        "from_addr": from_addr,
        "to_json": json.dumps([target], ensure_ascii=False) if target else "[]",
        "received_at_bj": prior.get("sent_at") or prior.get("updated_at"),
        "subject": prior.get("subject"),
        "body_text": prior.get("body_text") or "",
        "body_html": prior.get("body_html"),
    }


def _question_snippets(value: Any) -> list[str]:
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return []
    found = []
    for match in re.finditer(r"([^?？]{3,300}[?？])", text):
        question = match.group(1).strip()
        if question and question not in found:
            found.append(question)
        if len(found) >= 4:
            break
    return found


def _followup_memory(
    conn, task: dict[str, Any], *, history: list[dict[str, Any]],
    focus_products: list[str],mailbox_account_id: str | None = None,
) -> dict[str, Any]:
    """Build explicit conversational memory for personalized follow-up.

    Raw recent_history remains in the provider context. This layer makes prior
    attempts, customer replies, earlier questions, current purpose and
    customer-specific product evidence explicit so the Provider does not have
    to infer them from a mixed event stream.
    """
    cid = task["customer_id"]
    # The caller supplies provenance-scoped events, including any independently
    # proved old Alex 4192 events. Re-querying the strict new mailbox ID here
    # discarded real buyer replies from the conversation memory.
    rows=sorted((dict(r) for r in history),
                key=lambda r:(str(r.get("occurred_at_bj") or ""),str(r.get("id") or "")))
    for row in rows:
        row["body"] = str(row.get("body") or "")
        row["summary"] = str(row.get("summary") or "")
        row["related_products"] = _loads(row.get("related_products"))

    outbound = [r for r in rows if str(r.get("direction") or "").lower() in {"out", "outbound"}]
    replies = [
        r for r in rows
        if str(r.get("direction") or "").lower() in {"in", "inbound"}
        and str(r.get("event_type") or "") == "客户回复"
    ]

    attempts = [{
        "event_id": r.get("id"),
        "channel": r.get("channel"),
        "occurred_at_bj": r.get("occurred_at_bj"),
        "subject": r.get("subject"),
        "summary": r.get("summary"),
        "body_excerpt": str(r.get("body") or ""),
        "related_products": r.get("related_products") or [],
        "outcome": r.get("outcome"),
    } for r in outbound]

    customer_replies = [{
        "event_id": r.get("id"),
        "channel": r.get("channel"),
        "occurred_at_bj": r.get("occurred_at_bj"),
        "subject": r.get("subject"),
        "summary": r.get("summary"),
        "body_excerpt": str(r.get("body") or ""),
        "related_products": r.get("related_products") or [],
    } for r in replies]

    asked_topics = []
    for r in outbound:
        questions = _question_snippets(r.get("body"))
        if not questions and r.get("summary"):
            questions = _question_snippets(r.get("summary"))
        if questions or r.get("subject"):
            asked_topics.append({
                "event_id": r.get("id"),
                "subject": r.get("subject"),
                "questions": questions,
                "summary": r.get("summary"),
            })

    event_product_evidence = []
    for r in rows:
        products = list(dict.fromkeys(r.get("related_products") or []))
        if products:
            event_product_evidence.append({
                "event_id": r.get("id"),
                "direction": r.get("direction"),
                "channel": r.get("channel"),
                "occurred_at_bj": r.get("occurred_at_bj"),
                "products": products,
            })
    opportunity_id = str(task.get("opportunity_id") or "").strip() or None
    if opportunity_id:
        quote_rows = conn.execute(
            """SELECT product_code,product_name,created_at,valid_until
               FROM quotes WHERE customer_id=? AND opportunity_id=?
               ORDER BY created_at DESC,id DESC""",
            (cid, opportunity_id),
        ).fetchall()
    else:
        quote_rows = conn.execute(
            """SELECT product_code,product_name,created_at,valid_until
               FROM quotes WHERE customer_id=?
               ORDER BY created_at DESC,id DESC""",
            (cid,),
        ).fetchall()
    quote_product_evidence = [dict(r) for r in quote_rows]

    first_email=next((r for r in outbound if r.get("channel")=="email"),None)
    return {
        "first_outbound": first_email,
        "customer_replies": customer_replies,
        "previous_attempts": {
            "count": len(outbound),
            "items": attempts,
        },
        "asked_topics": asked_topics,
        "current_purpose": {
            "task_id": task.get("id"),
            "action": task.get("action"),
            "note": str(task.get("note") or ""),
            "kind": task.get("kind"),
            "due_date": task.get("due_date"),
            "opportunity_id": opportunity_id,
        },
        "product_evidence": {
            "focus_products": focus_products,
            "event_products": event_product_evidence,
            "quoted_products": quote_product_evidence,
        },
        # Kept to make the source of this structured layer auditable.
        "recent_history_count": len(history),
    }


def _confirmed_quotation_reference(conn, customer_id: str, opportunity_id: str,
                                   mailbox_account_id: str | None = None) -> dict | None:
    """Use only a quotation actually linked to an SMTP-sent CRM message.

    An opportunity's inferred product fit is not evidence of a sent offer.
    Send the provider product names/date, not historical unit prices or a
    fabricated quotation-validity period.
    """
    # The existing 4192 sent quote may be mailbox-unbound. Never accept it
    # merely because the current customer owner is Alex: validate original
    # SMTP success, contact, recipient and SAME physical sender independently.
    rows=conn.execute(
        """SELECT e.* FROM email_outbox e
           WHERE e.customer_id=? AND e.status IN ('sent','sent_archive_failed')
             AND e.sent_at IS NOT NULL AND EXISTS (
               SELECT 1 FROM quotes q WHERE q.customer_id=e.customer_id
                 AND q.opportunity_id=? AND q.event_id=e.crm_event_id)
           ORDER BY e.sent_at DESC,e.id DESC""",
        (customer_id,opportunity_id)).fetchall()
    authorized=None
    if mailbox_account_id:
        import ai_mailbox_history_scope as HISTORY_SCOPE
        owner=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                           (customer_id,)).fetchone()
        scoped=HISTORY_SCOPE.scoped_history(
            conn,customer_id,owner[0] if owner else None,mailbox_account_id)
        authorized={r["id"] for r in (scoped or {}).get("sent",[])}
    source=next((dict(r) for r in rows
                 if authorized is None or r["id"] in authorized),None)
    if not source:
        return None
    products=[]
    for r in conn.execute(
        """SELECT DISTINCT TRIM(q.product_code) product_code
           FROM quotes q WHERE q.customer_id=? AND q.opportunity_id=?
             AND q.event_id=? AND TRIM(COALESCE(q.product_code,''))<>''
           ORDER BY q.id LIMIT 12""",
        (customer_id,opportunity_id,source["crm_event_id"]),
    ):
        if r["product_code"] not in products:
            products.append(r["product_code"])
    return {
        "source":"sent_quotation_outbox",
        "sent_outbox_id":source["id"],
        "sent_event_id":source["crm_event_id"],
        "sent_at_beijing":source["sent_at"],
        "product_codes":products,
        "prices_and_validity_not_authorized_for_requotation":True,
    }


def compose_quotation_replacement(conn, customer: dict, contact: dict, task: dict) -> dict:
    """AI quote-followup copy for rebuilding a safely cancelled SMTP job.

    Preserve real sales stage and original sent offer; never invoke the
    cold-outreach Provider or send/approve anything from this function.
    """
    # The quotation-replacement template still references Alex's approved
    # signature and an original thread. Until its per-owner frozen sender
    # pipeline is verified, reject before any AI call in multiuser mode.
    import multi_sales_email_policy as MULTI_POLICY
    current_owner=conn.execute(
        "SELECT owner_user_id FROM customers WHERE id=?",
        (customer["id"],)).fetchone()
    if MULTI_POLICY.multi_mode_enabled() or (
            MULTI_POLICY.native_employee_drafts_enabled()
            and (not current_owner or current_owner[0]!="usr_alex")):
        raise EmailFollowupError(
            "Account-scoped quotation replacement requires separate identity review")

    oid=str(task.get("opportunity_id") or "").strip()
    quote=_confirmed_quotation_reference(conn,customer["id"],oid) if oid else None
    if not quote:
        raise EmailFollowupError("商机报价跟进缺少真实已发送的报价证据")
    latest=conn.execute(
        """SELECT * FROM email_outbox WHERE id=? AND customer_id=?
           AND lower(trim(to_addr))=lower(trim(?))
           AND status IN ('sent','sent_archive_failed')""",
        (quote["sent_outbox_id"],customer["id"],contact["email"]),
    ).fetchone()
    if not latest:
        raise EmailFollowupError("原报价未发送给当前联系人，不能冒充该邮件的跟进")
    allowed=EAIS._allowed_products(conn)
    matched={str(x).upper() for x in quote["product_codes"]}
    offer_products=[p for p in allowed if str(p.get("code") or "").upper() in matched]
    valid={str(p.get("code") or "").upper() for p in offer_products}
    quote["product_codes"]=[x for x in quote["product_codes"] if x.upper() in valid]
    if not quote["product_codes"]:
        raise EmailFollowupError("报价产品未通过当前目录核对")
    history=EAIS._recent_history(conn,customer["id"],None)
    memory=_followup_memory(conn,task,history=history,focus_products=quote["product_codes"])
    parent=dict(latest)
    from contact_identity_policy import load_customer_contacts, recipient_context
    quote_customer_contacts=load_customer_contacts(conn,customer.get("id"))
    quote_identity=recipient_context(
        contact,customer_contacts=quote_customer_contacts,
        company_name=customer.get("name"))
    context={
        "task":{"id":task["id"],"task_type":"opportunity_follow_quote_sample",
                "action":task.get("action"),"due_date":task.get("due_date")},
        "customer":{"id":customer["id"],"name":customer.get("name"),
                    "country":customer.get("country")},
        "contact":{"id":contact.get("id"),"name":contact.get("name"),"role":contact.get("role"),
                   "role_class":contact.get("role_class"),"email":contact.get("email"),
                   "identity_and_greeting":quote_identity},
        "latest_outbound":{"subject":parent["subject"],
                           "body":LBC.strip_email_signature(parent.get("body_text") or ""),
                           "sent_at":parent["sent_at"],"to_addr":parent["to_addr"]},
        "recent_history":history,
        "followup_memory":memory,
        "confirmed_quotation_reference":quote,
        "opportunity_context":{"id":oid,"objective":"follow_quote_sample",
                               "product_codes":quote["product_codes"]},
        "allowed_products":offer_products,
        "focus_products":quote["product_codes"],
        "luoke_business_context":LBC.provider_context(conn,technical=True),
        "constraints":{"rules":[
            "Write warm, fluent B2B English for a buyer who received our actual quotation.",
            "Use the verified recipient's name, a natural courteous opener where suitable, and short readable paragraphs.",
            "Refer to the exact sent date and quoted grades once so the customer identifies the offer.",
            "Ask whether the buyer has reviewed the prices and welcome feedback or upcoming purchasing plans.",
            "Procurement referral is optional and only appropriate when the recipient's role is uncertain.",
            "This is a real quotation follow-up, NEVER a cold introduction. Retain its existing Re: thread.",
            "Never repeat prices, invent validity, imply costs changed, or claim fixed pricing.",
            "Do not append a closing signature: CRM adds the approved Alex Li signature.",
            "An ordinary safe follow-up is not blocked merely for lack of new buyer evidence.",
            "Never approve, schedule or send: human approval is required.",
        ]},
    }
    import ai_writing_correspondence_adapter as THREE_LAYER_REPLY
    if conn.in_transaction:
        conn.commit()
    raw=THREE_LAYER_REPLY.generate(
        conn,customer["id"],contact.get("id"),context,
        lane="followup",legacy_provider=AIP.generate_followup,
        thread_subject=str(parent.get("subject") or ""))
    normalized=_normalize(raw,context)
    if normalized.get("risk_flags"):
        raise EmailFollowupError(
            "AI 报价跟进文案未通过业务核验："+",".join(normalized["risk_flags"][:4]))
    return {
        "subject":normalized["subject"],"body":normalized["body"],
        "parent":parent,
        "provider_audit":raw.get("_provider_audit") or {},
        "context_hash":_json_hash({"prompt_version":AIP.FOLLOWUP_PROMPT_VERSION,
                                   "context":context}),
    }


def _exact_product_codes_in_text(value: Any, allowed: list[dict[str, Any]]) -> list[str]:
    """Extract only exact CRM catalog product-code tokens from free text.

    This is deterministic evidence recovery for legacy events whose related_products
    field was empty.  Product names/categories are intentionally ignored so we do
    not infer commercial intent from ordinary prose.
    """
    text = str(value or "").upper()
    if not text:
        return []
    found: list[str] = []
    for product in allowed:
        code = str(product.get("code") or "").strip()
        if not code:
            continue
        if re.search(rf"(?<![A-Z0-9]){re.escape(code.upper())}(?![A-Z0-9])", text):
            if code not in found:
                found.append(code)
    return found


def _focus_products(conn, task: dict[str, Any], history: list[dict[str, Any]],
                    allowed: list[dict[str, Any]],
                    mailbox_account_id: str | None = None) -> list[str]:
    idx = EAIS._product_index(allowed)
    found: list[str] = []

    def add(value: Any) -> None:
        token = str(value or "").strip()
        canonical = idx.get(token.upper())
        if canonical and canonical not in found:
            found.append(canonical)

    if task.get("event_id"):
        scope,scope_args=_personal_event_scope(mailbox_account_id)
        ev = conn.execute("SELECT e.related_products FROM events e WHERE e.id=?"+
                          scope,(task["event_id"],*scope_args)).fetchone()
        if ev:
            for p in _loads(ev["related_products"]):
                add(p)
    for ev in history:
        for p in ev.get("related_products") or []:
            add(p)
        if str(ev.get("direction") or "").lower() in {"out", "outbound"}:
            outbound_text = "\n".join(
                str(ev.get(key) or "") for key in ("subject", "summary", "body")
            )
            for code in _exact_product_codes_in_text(outbound_text, allowed):
                add(code)
    opportunity_id = str(task.get("opportunity_id") or "").strip() or None
    if opportunity_id:
        quote_rows = conn.execute(
            """SELECT product_code FROM quotes WHERE customer_id=? AND opportunity_id=?
               ORDER BY created_at DESC LIMIT 12""",
            (task["customer_id"], opportunity_id),
        )
    else:
        quote_rows = conn.execute(
            "SELECT product_code FROM quotes WHERE customer_id=? ORDER BY created_at DESC LIMIT 12",
            (task["customer_id"],),
        )
    for q in quote_rows:
        add(q["product_code"])

    text = f"{task.get('action') or ''}\n{task.get('note') or ''}".upper()
    for p in allowed:
        code = str(p.get("code") or "").strip()
        aliases = EAIS._aliases(p.get("aliases"))
        if code and any(
            re.search(rf"(?<![A-Z0-9]){re.escape(token.upper())}(?![A-Z0-9])", text)
            for token in [code, *aliases] if token
        ):
            add(code)
    return found[:5]


def _existing_generation(conn, task_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM email_followup_generation WHERE task_id=?", (task_id,)
    ).fetchone()
    return decode(row) if row else None


def _structured_channel(task: dict[str, Any]) -> str | None:
    """Return authoritative channel from task-rule-v1 when present.

    Structured Tasks must not be re-interpreted from prose.  The cadence worker
    writes policy_json.channel='email'; treating its explanatory note as the
    channel source caused valid follow-ups to be blocked as ambiguous_channel.
    """
    if not str(task.get("rule_version") or "").strip():
        return None
    raw = task.get("policy_json")
    if not raw:
        return None
    try:
        policy = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    channel = str(policy.get("channel") or "").strip().lower()
    return channel if channel in {"email", "whatsapp", "any"} else None


def _authoritative_legacy_channel(conn, task: dict[str, Any]) -> str | None:
    """Infer legacy follow-up channel only from direct real outbound evidence.

    Prose remains non-authoritative.  A linked outbound event is strong enough to
    continue on that channel; otherwise a source Task is accepted only when its
    real sent transport history resolves to exactly one channel.
    """
    customer_id = str(task.get("customer_id") or "").strip()
    if not customer_id:
        return None
    for event_id in (task.get("source_event_id"), task.get("event_id")):
        eid = str(event_id or "").strip()
        if not eid:
            continue
        row = conn.execute(
            """SELECT channel,direction FROM events
               WHERE id=? AND customer_id=? LIMIT 1""",
            (eid, customer_id),
        ).fetchone()
        if not row or str(row["direction"] or "").lower() != "out":
            continue
        channel = str(row["channel"] or "").strip().lower()
        if channel in {"email", "whatsapp"}:
            return channel

    source_task_id = str(task.get("source_task_id") or "").strip()
    if not source_task_id:
        return None
    channels = set()
    if conn.execute(
        """SELECT 1 FROM email_outbox
           WHERE task_id=? AND status IN ('sent','sent_archive_failed') LIMIT 1""",
        (source_task_id,),
    ).fetchone():
        channels.add("email")
    if conn.execute(
        "SELECT 1 FROM whatsapp_outbox WHERE task_id=? AND status='sent' LIMIT 1",
        (source_task_id,),
    ).fetchone():
        channels.add("whatsapp")
    return next(iter(channels)) if len(channels) == 1 else None


def _is_explicit_system_cadence_due(task: dict[str, Any], due_raw: str) -> bool:
    """A midnight Beijing timestamp can be exact after customer-timezone conversion."""
    if len(due_raw) < 16:
        return False
    note = str(task.get("note") or "")
    return bool(
        "【系统节奏任务 customer-cadence-v2】" in note
        and str(task.get("task_type") or "") == "no_reply_followup"
        and str(task.get("trigger_type") or "") == "no_reply_at"
        and str(task.get("trigger_at") or "").strip()[:16] == due_raw[:16]
    )


def _block_reason(conn, task: dict[str, Any], customer: dict[str, Any],
                  *, ignore_outbox_id: str | None = None,
                  preferred_contact_id: str | None = None,
                  now: datetime.datetime | None = None,
                  allow_same_day_early_prepare: bool = False,
                  verified_employee_draft: bool = False,
                  mailbox_account_id: str | None = None) -> tuple[str | None, str | None, dict[str, Any] | None]:
    now = now or datetime.datetime.now()
    if task.get("status") != "open":
        return "task_not_open", None, None
    if task.get("kind") not in {"action", "follow_up"}:
        return "task_not_actionable", None, None
    if not task.get("is_send"):
        return "task_not_send", None, None
    due_raw = str(task.get("due_date") or "").strip()
    due = _dt(due_raw)
    midnight_is_explicit = _is_explicit_system_cadence_due(task, due_raw)
    if not due or len(due_raw) < 16 or (due_raw[11:16] == "00:00" and not midnight_is_explicit):
        return "ambiguous_due_time", None, None
    if due > now and not (
        allow_same_day_early_prepare and due.date() == now.date()
    ):
        return "task_not_due", None, None
    if now - due > datetime.timedelta(days=_MAX_OVERDUE_DAYS):
        return "stale_overdue_task", None, None
    # Authoritative send evidence defines the no-reply window, not the task
    # creation time (which can be minutes after the actual first email).
    # Recheck immediately before AI generation to avoid early/stale follow-ups.
    import cadence_due_draft_service as DUE_DRAFT
    if DUE_DRAFT.system_cadence(task):
        import cadence_policy_owner_service as CADENCE_OWNER
        current_owner = CADENCE_OWNER.decision(conn, task["customer_id"])
        if current_owner.get("owner") != CADENCE_OWNER.task_owner(task["task_type"]):
            if current_owner.get("reason") in {"customer_replied_after_last_send", "verified_inbound_reply"}:
                return "customer_replied_since_last_actual_send", None, None
            if current_owner.get("reason") == "active_commercial_opportunity":
                return "customer_has_active_opportunity", None, None
            return "cadence_policy_owner_conflict", None, None

        import customer_cadence_service as CCS
        history = CCS._outbound_history(conn, task["customer_id"])
        if not history:
            return "cadence_no_confirmed_outbound", None, None
        sent_anchor = history["last_at"]
        last_noted = re.search(r"最近外发：([^；\n]+)", str(task.get("note") or ""))
        if last_noted and str(last_noted.group(1)).strip() != sent_anchor:
            return "cadence_superseded_by_new_outbound", None, None
        if (CCS._reliable_reply_after(conn, task["customer_id"], sent_anchor)
                or _has_real_reply_after(conn, task["customer_id"], sent_anchor)):
            return "customer_replied_since_last_actual_send", None, None
        if CCS._has_active_opportunity(conn, task["customer_id"]):
            return "customer_has_active_opportunity", None, None

    lifecycle = CLS.automatic_outreach_guard(conn, task["customer_id"])
    if not lifecycle["allowed"]:
        return lifecycle["blocked"], None, None
    if customer.get("owner") == "Iris Sun" and not verified_employee_draft:
        return "customer_owned_by_iris", None, None

    structured_channel = _structured_channel(task)
    evidence_channel = (
        _authoritative_legacy_channel(conn, task)
        if structured_channel in {None, "any"}
        else None
    )
    effective_channel = (
        structured_channel if structured_channel in {"email", "whatsapp"}
        else evidence_channel
    )
    if effective_channel == "whatsapp":
        return "non_email_channel", None, None
    if effective_channel != "email":
        # Legacy / channel='any' tasks still fail closed unless either direct
        # transport/event evidence or their prose makes one channel unambiguous.
        channel_text = f"{task.get('action') or ''}\n{task.get('note') or ''}"
        has_email, has_wa = bool(_EMAIL_RE.search(channel_text)), bool(_WA_RE.search(channel_text))
        if has_wa and not has_email:
            return "non_email_channel", None, None
        if has_wa and has_email:
            return "ambiguous_channel", None, None
        if not has_email:
            return "ambiguous_channel", None, None

    anchor = _anchor_at(conn, task)
    if not anchor:
        return "missing_task_anchor", None, None
    if _has_real_reply_after(conn, task["customer_id"], anchor, mailbox_account_id):
        return "customer_replied_after_anchor", anchor, None

    sql = """SELECT id,status FROM email_outbox
             WHERE customer_id=? AND status IN ('draft','awaiting_approval','approved','scheduled','sending')"""
    args: list[Any] = [task["customer_id"]]
    if mailbox_account_id:
        sql += " AND mailbox_account_id=?"
        args.append(mailbox_account_id)
    # A pending approval to a *different* named person must not freeze the
    # general mailbox's own no-reply thread. Keep exact same-recipient guards.
    if _is_no_reply_followup_task(task):
        sent_to = conn.execute("""SELECT contact_id,to_addr FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
             AND trim(COALESCE(smtp_message_id,''))<>''
           ORDER BY sent_at DESC,id DESC LIMIT 1""",(task["customer_id"],)).fetchone()
        if sent_to:
            sql += " AND (contact_id=? OR lower(trim(COALESCE(to_addr,'')))=?)"
            args.extend([sent_to['contact_id'],str(sent_to['to_addr'] or '').strip().lower()])
    if ignore_outbox_id:
        sql += " AND id<>?"
        args.append(ignore_outbox_id)
    active = conn.execute(sql + " ORDER BY updated_at DESC LIMIT 1", args).fetchone()
    if active:
        return f"active_email_outbox:{active['id']}:{active['status']}", anchor, None

    if preferred_contact_id:
        sendable = {
            c["id"]: c for c in _sendable_contacts(conn, task["customer_id"])
        }
        contact = sendable.get(preferred_contact_id)
        if not contact:
            return "preferred_contact_not_sendable", anchor, None
        contact_error = None
    else:
        contact, contact_error = _pick_contact(conn, task["customer_id"],
            preserve_sent_thread=_is_no_reply_followup_task(task))
    if contact_error:
        return contact_error, anchor, None
    import sales_recipient_policy as SALES_ROUTE
    if contact and SALES_ROUTE.sales_address(conn,task["customer_id"],contact.get("email"),contact):
        return SALES_ROUTE.REASON,anchor,None
    import lanjing_manual_info_followup as INFO_HANDOFF
    if contact and INFO_HANDOFF.paused_recipient(
            conn,task["customer_id"],contact.get("email")):
        return "manual_generic_contact_research_pause", anchor, None
    return None, anchor, contact


def _upsert_state(conn, *, task: dict[str, Any], existing: dict[str, Any] | None,
                  contact_id: str | None, input_hash: str, anchor_at: str | None,
                  status: str, block_reason: str | None = None, summary: str | None = None,
                  focus_products: list[str] | None = None,
                  unsupported_products: list[str] | None = None,
                  subject: str | None = None, body: str | None = None,
                  risks: list[str] | None = None, confidence: float | None = None,
                  provider_payload: dict[str, Any] | None = None,
                  outbox_id: str | None = None, error: str | None = None) -> str:
    now = now_str()
    gid = existing.get("id") if existing else IdGen(conn, "email_followup_generation", "FUP").next()
    provider_audit = (
        (provider_payload or {}).get("_provider_audit")
        if isinstance(provider_payload, dict) else None
    )
    actual_mode = (
        str((provider_audit or {}).get("provider_mode") or "").strip()
        or AIP.current_mode()
    )
    actual_model = (
        str((provider_audit or {}).get("model") or "").strip()
        or AIP.current_model()
    )
    values = (
        task["customer_id"], contact_id, actual_mode, actual_model, AIP.FOLLOWUP_PROMPT_VERSION,
        input_hash, anchor_at, status, block_reason, summary,
        json.dumps(focus_products or [], ensure_ascii=False),
        json.dumps(unsupported_products or [], ensure_ascii=False),
        subject, body, json.dumps(risks or [], ensure_ascii=False), confidence,
        json.dumps(provider_payload or {}, ensure_ascii=False),
        outbox_id, error, now, now,
    )
    if existing:
        conn.execute(
            """UPDATE email_followup_generation SET
               customer_id=?,contact_id=?,provider=?,model=?,prompt_version=?,input_hash=?,
               anchor_at=?,status=?,block_reason=?,summary=?,focus_products_json=?,
               unsupported_products_json=?,suggested_subject=?,suggested_body=?,
               risk_flags_json=?,confidence=?,provider_payload_json=?,outbox_id=?,error=?,
               generated_at=?,updated_at=? WHERE id=?""",
            (*values, gid),
        )
    else:
        conn.execute(
            """INSERT INTO email_followup_generation(
               id,task_id,customer_id,contact_id,provider,model,prompt_version,input_hash,
               anchor_at,status,block_reason,summary,focus_products_json,
               unsupported_products_json,suggested_subject,suggested_body,risk_flags_json,
               confidence,provider_payload_json,outbox_id,error,generated_at,created_at,updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                gid, task["id"], task["customer_id"], contact_id, AIP.current_mode(), AIP.current_model(),
                AIP.FOLLOWUP_PROMPT_VERSION, input_hash, anchor_at, status, block_reason,
                summary, json.dumps(focus_products or [], ensure_ascii=False),
                json.dumps(unsupported_products or [], ensure_ascii=False), subject, body,
                json.dumps(risks or [], ensure_ascii=False), confidence,
                json.dumps(provider_payload or {}, ensure_ascii=False), outbox_id, error,
                now, now, now,
            ),
        )
    SV.log_change(
        conn, "email_followup_generation", gid, "status",
        existing.get("status") if existing else None, status,
        reason=f"半自动跟进待办 {task['id']}；不自动批准/发送", actor="system",
    )
    return gid


def _normalize(raw: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    allowed = context.get("allowed_products") or []
    policy_catalog = (
        ((context.get("luoke_business_context") or {}).get("product_policy") or {})
        .get("sellable_product_catalog") or []
    )
    # Match focus_products against the FULL sellable catalog (not just the
    # narrowed opportunity shortlist) and allow product family names.
    full_idx = EAIS._product_index(policy_catalog or allowed)
    provider_advisories = [str(x).strip() for x in raw.get("risk_flags") or [] if str(x).strip()]
    risks: list[str] = []
    focus, unsupported = [], []
    sku_code_re = re.compile(r"^(?:AO|UV|HALS|FR)[- ]?\d+[A-Z0-9-]*$", re.I)
    for value in raw.get("focus_products") or context.get("focus_products") or []:
        token = str(value or "").strip()
        if not token:
            continue
        canonical = LBC.resolve_product_code(token, full_idx) or full_idx.get(token.upper())
        if canonical:
            if canonical not in focus:
                focus.append(canonical)
        elif sku_code_re.match(token) and token not in unsupported:
            unsupported.append(token)
    for token in unsupported:
        risks.append(f"unknown_product:{token}")

    latest = context.get("latest_outbound") or {}
    task_context = context.get("task") or {}
    subject = str(raw.get("suggested_subject") or latest.get("subject") or "").strip()
    # Only thread-like follow-ups should acquire Re:. Bounce recovery and a newly
    # referred contact are both fresh messages to a different recipient and must
    # never pretend that recipient participated in the old thread.
    is_bounce_recovery = "退信恢复" in str(task_context.get("action") or "")
    is_referral_first_contact = str(task_context.get("task_type") or "") == "referral_followup"
    # 4192→4193 does NOT change Alex's address or the ongoing conversation.
    # Only a different recipient / bounce-recovery path starts a new thread.
    new_supplier_thread = is_bounce_recovery or is_referral_first_contact
    # When the actual parent has an RFC message-id, it—not the provider's
    # proposed marketing title—is the thread subject. Changing the subject
    # in an otherwise correct Re:/In-Reply-To chain can split conversation
    # history in recipients' mail clients.
    if (latest.get("message_id") and not new_supplier_thread
            and latest.get("subject")):
        subject=str(latest["subject"]).strip()
    if latest and not new_supplier_thread and subject and not re.match(r"^\s*re\s*:", subject, re.I):
        subject = "Re: " + subject
    if new_supplier_thread:
        subject = re.sub(r"^\s*re\s*:\s*", "", subject, flags=re.I)
        # This is NOT a reply to the new recipient, so an old buyer-sounding
        # subject must not be inherited. Preserve prior subjects only when
        # continuing the real recipient's original message-id thread.
    if LBC.PUBLIC_BRAND == "lanjing" and (new_supplier_thread or not latest):
        # All new-contact/no-verified-thread drafts are seller offers.
        import first_touch_subject_policy as SUPPLIER_SUBJECT
        subject,_=SUPPLIER_SUBJECT.supplier_subject(
            subject,evidence=context.get("evidence"))
    if not subject:
        subject = "Follow-up from " + LBC.COMPANY["short_name"]
    subject = subject[:300]
    body = EAIS._reply_body(raw.get("suggested_body"))
    if not body:
        risks.append("missing_followup_body")
    if body and EAIS._PRICE_RE.search(body):
        risks.append("price_claim_in_followup")
    if body and EAIS._UNSUPPORTED_CLAIM_RE.search(body):
        risks.append("unsupported_claim_in_followup")
    previous_body = str(latest.get("body") or "")
    comparable_body = LBC.strip_email_signature(body)
    comparable_previous = LBC.strip_email_signature(previous_body)
    if (
        comparable_body
        and comparable_previous
        and not is_referral_first_contact
        and _body_similarity(comparable_body, comparable_previous) >= 0.90
    ):
        risks.append("followup_too_similar_to_latest_outbound")
    # Owner retired product-count gates on 2026-11-11: research-backed follow-ups
    # may legitimately introduce or reference 3+ relevant sellable grades.
    # Verbatim repetition is still caught above by _body_similarity >= 0.78.
    if body:
        policy_catalog = (
            ((context.get("luoke_business_context") or {}).get("product_policy") or {})
            .get("sellable_product_catalog") or []
        )
        risks.extend(
            LBC.validate_customer_facing_text(
                body,
                task_allowed_products=context.get("allowed_products") or [],
                sellable_products=policy_catalog,
            )
        )
    # A D7 / later follow-up need not repeat the supplier's country in every
    # email.  Missing a literal English keyword is not a factual risk and must
    # not prevent a properly checked draft from reaching human approval.

    try:
        confidence = float(raw.get("confidence")) if raw.get("confidence") is not None else None
    except (TypeError, ValueError):
        confidence = None
    if confidence is not None:
        confidence = max(0.0, min(1.0, confidence))
    return {
        "summary": str(raw.get("summary") or "").strip()[:3000],
        "focus_products": focus[:5],
        "unsupported_products": unsupported,
        "subject": subject,
        "body": body,
        "risk_flags": list(dict.fromkeys(risks)),
        "provider_risk_advisories": list(dict.fromkeys(provider_advisories)),
        "confidence": confidence,
        "followup_decision": (str(raw.get("followup_decision") or "send_candidate").strip()),
        "decision_reason": str(raw.get("decision_reason") or "").strip()[:1200],
    }


def _research_first_task(conn, task, reason, audit):
    """Transition repeated-gateway cadence into automatic research, not a send Task.

    Uses an existing General Task Worker contact_research type and its valid
    task-rule policy.  No new outbound, approval, SMTP, or new task is created.
    """
    import task_rule_policy as TRP
    before=dict(conn.execute("SELECT * FROM tasks WHERE id=?",(task["id"],)).fetchone())
    if before.get("status")!="open" or before.get("task_type") not in (
            "no_reply_followup","lanjing_development_followup"):
        return False
    policy=TRP.policy_to_json({
        "on_reply":"analyze_reply","on_no_reply":"research_contact",
        "on_no_contact":"retry_contact","channel":"email",
        "requires_approval":False,"allow_channel_switch":False},
        default_requires_approval=False)
    stamp=now_str()
    line=("【跟进商务质量复核】此前多次向同一收件邮箱请求采购转介仍无回复；"
          "转为自动核验具名采购/技术联系人及官网新应用证据。"
          "核实后再由 AI 判断是否需要开发新邮件，不能自动批准或发送。"
          f" anchor={audit.get('last_sent_id') or ''};"
          f" 依据：{','.join(audit.get('referral_sent_ids') or []) or '发送历史'}；"
          f"原因：{reason}")
    note=(str(before.get("note") or "").rstrip()+"\n"+line)[:5000]
    cur=conn.execute(
        """UPDATE tasks SET kind='waiting',is_send=0,task_type='contact_research',
           rule_version=?,requires_approval=0,auto_policy='research_contact',
           policy_json=?,action=?,note=?,next_worker_at=due_date,
           worker_state='pending',updated_at=?
           WHERE id=? AND status='open' AND task_type=?""",
        (TRP.TASK_RULE_VERSION,policy,
         "自动研究采购/技术联系人及具体助剂应用（研究完成后再评估跟进）",
         note,stamp,task["id"],before["task_type"]))
    if cur.rowcount!=1:return False
    after=dict(conn.execute("SELECT * FROM tasks WHERE id=?",(task["id"],)).fetchone())
    SV.log_changes(conn,"tasks",task["id"],before,after,
                   actor="followup_commercial_quality",
                   reason="重复采购转介未获回复：保持30天检查节点，先研究而非自动生成邮件")
    return True


def _create_draft(
    conn, task: dict[str, Any], contact: dict[str, Any],
    normalized: dict[str, Any], *, provider_meta: dict[str, Any] | None = None,
    ai_context_hash: str | None = None,
    not_before_beijing: str | None = None,
    expected_employee_sender: dict | None = None,
    buyer_product_decision: dict | None = None,
) -> str:
    import sales_recipient_policy as SALES_ROUTE
    if SALES_ROUTE.sales_address(conn,task["customer_id"],contact.get("email"),contact):
        raise EmailFollowupError(SALES_ROUTE.REASON)
    if expected_employee_sender:
        import multi_sales_email_policy as EMPLOYEE_POLICY
        from multi_sales_mailbox import MailboxIdentityError
        current=EMPLOYEE_POLICY.ai_sender_context(conn,task["customer_id"])
        if not current or any(
            current[key]!=expected_employee_sender[key]
            for key in ("user_id","mailbox_account_id","signature_hash")
        ):
            raise MailboxIdentityError(
                "personal_followup_sender_changed_during_ai")
    attachment_auto = EAS.auto_select(normalized["subject"], normalized["body"], conn=conn)
    attachment_items = attachment_auto.get("attachments") or [] if attachment_auto.get("requested") else []
    attachments_json = json.dumps(attachment_items, ensure_ascii=False)
    initial_status = "draft" if attachment_auto.get("unresolved") else "awaiting_approval"
    customer = conn.execute(
        "SELECT id,country,tz,owner_user_id FROM customers WHERE id=?", (task["customer_id"],)
    ).fetchone()
    send_at_beijing = None
    if customer:
        import customer_timezone_inference as TZ_INFER
        send_at_beijing = TZ_INFER.send_plan_for_customer(
            conn,
            dict(customer),
            to_addr=contact.get("email") if isinstance(contact, dict) else None,
            owner_user_id=customer["owner_user_id"],
            allow_fallback=True,
        ).get("email_bj")
    if not_before_beijing:
        floor = str(not_before_beijing).strip()[:16]
        if floor and (not send_at_beijing or send_at_beijing < floor):
            send_at_beijing = floor
    import multi_sales_email_policy as MULTI_SALES_POLICY
    personal_signature = None
    if MULTI_SALES_POLICY.multi_mode_enabled():
        import multi_sales_commercial_lane as PERSONAL_LANE
        import multi_sales_mailbox as PERSONAL_MAIL
        owner = PERSONAL_LANE.require_personal(conn,task["id"])
        personal_signature = PERSONAL_MAIL.signature_snapshot(
            conn,owner["mailbox_account_id"])
    elif MULTI_SALES_POLICY.native_employee_drafts_enabled():
        sender = MULTI_SALES_POLICY.ai_sender_context(conn,task["customer_id"])
        if sender:
            personal_signature = sender["signature"]
    thread_parent = _linked_outbound_thread_parent(
        conn, task, contact,personal_sender=expected_employee_sender)
    if thread_parent:
        # The actual SMTP parent governs both subject and RFC references.
        # Provider text does NOT get to rename a verified email conversation.
        original_subject=_verified_outbound_reply_subject(thread_parent)
        if not original_subject:
            raise EmailFollowupError("verified_parent_missing_subject")
        normalized={**normalized,"subject":original_subject}
        body_text = ERB.build_reply_body(
            normalized["body"],thread_parent,
            signature_text=(personal_signature or {}).get("signature_text"))
        body_html = ERB.build_reply_html(
            normalized["body"],thread_parent,
            signature_text=(personal_signature or {}).get("signature_text"),
            signature_html=(personal_signature or {}).get("signature_html"))
        in_reply_to, references = ERB.reply_thread_fields(thread_parent)
    else:
        if personal_signature:
            body_text = LBC.ensure_email_signature(
                normalized["body"],personal_signature["signature_text"])
            body_html = LBC.ensure_email_html_signature(
                normalized["body"],personal_signature["signature_text"],
                personal_signature["signature_html"])
        else:
            body_text = LBC.ensure_email_signature(normalized["body"])
            body_html = LBC.ensure_email_html_signature(body_text)
        in_reply_to, references = "", []
    draft = {
        "to_addr": str(contact.get("email") or "").strip(),
        "cc": None,
        "subject": normalized["subject"],
        "body_text": body_text,
        "body_html": body_html,
        "attachments_json": attachments_json,
        "send_at_beijing": send_at_beijing,
        "in_reply_to": in_reply_to or None,
        "references_json": json.dumps(references, ensure_ascii=False),
    }
    draft["cc"] = EOS.with_default_quote_cc(
        draft["cc"], draft["subject"], draft["body_text"], draft["body_html"]
    )
    content_hash = EOS.compute_content_hash(draft)
    ABS.require_slot(conn, "email",customer_id=task["customer_id"])
    slot_meta = {}
    if customer:
        _cdict = dict(customer)
        final_slot = SV.finalize_outbox_schedule_slot(
            conn,
            country=_cdict.get("country"),
            tz=_cdict.get("tz"),
            send_at_beijing=send_at_beijing,
            mailbox_account_id=(expected_employee_sender or {}).get("mailbox_account_id"),
            owner_user_id=(expected_employee_sender or {}).get("user_id") or _cdict.get("owner_user_id"),
            is_reply=False,
            is_manual=False,
        )
        if final_slot.get("collision_retry_needed"):
            send_at_beijing = None
            draft["send_at_beijing"] = None
            slot_meta = {
                "schedule_collision_retry_needed": True,
                "schedule_collision_error": final_slot.get("collision_error"),
                "local_send_reason": "collision_check_retry_needed",
            }
            content_hash = EOS.compute_content_hash(draft)
        elif final_slot.get("send_at_beijing") != send_at_beijing:
            send_at_beijing = final_slot.get("send_at_beijing")
            draft["send_at_beijing"] = send_at_beijing
            content_hash = EOS.compute_content_hash(draft)
    email_id = IdGen(conn, "email_outbox", "EML").next()
    now = now_str()
    provider_meta = dict(provider_meta or {})
    meta_dict = {
        **slot_meta,
        "provider_audit": provider_meta,
        "buyer_product_decision": buyer_product_decision,
        "sender_binding": (
            {k: expected_employee_sender[k]
             for k in ("user_id", "mailbox_account_id", "signature_hash")}
            if expected_employee_sender else None
        ),
    }
    ai_metadata_json = (
        json.dumps(meta_dict, ensure_ascii=False)
        if provider_meta or expected_employee_sender or buyer_product_decision or slot_meta
        else "{}"
    )
    import approval_draft_persistence as DRAFT_DB
    DRAFT_DB.insert_sqlite(conn,DRAFT_DB.FOLLOWUP,
        (
            email_id, task["customer_id"], contact["id"], task["id"],
            draft["to_addr"], draft["cc"], draft["subject"], draft["body_text"], draft["body_html"], attachments_json,
            send_at_beijing, None, initial_status, "awaiting_approval", content_hash,
            draft["in_reply_to"], draft["references_json"], now, now,
            (provider_meta.get("provider_mode") or AIP.current_mode()) if provider_meta else None,
            (provider_meta.get("model") or AIP.current_model()) if provider_meta else None,
            AIP.FOLLOWUP_PROMPT_VERSION if provider_meta else None,
            ai_context_hash if provider_meta else None,
            ai_metadata_json,
        ),
    )
    import multi_sales_email_policy as MULTI_EMAIL
    MULTI_EMAIL.freeze_new_draft(conn, email_id)
    SV.log_change(
        conn, "email_outbox", email_id, "created", None, initial_status,
        reason=f"半自动跟进生成，来源待办 {task['id']}；必须人工批准" + (
            f"；附件自动匹配：{', '.join(attachment_items)}" if attachment_items else ""
        ), actor="system",
    )
    return email_id


def reconcile_untouched_followup_subjects(conn, *, limit=24):
    """Correct untouched AI-created same-recipient reply titles, audit-only.

    Never touch a human-edited/held/approved/queued/sent message. A candidate
    must already have the exact original SMTP parent/quoted body and must
    pass strict multi_sales_sent_parent_proof.exact_parent after correction.
    """
    import multi_sales_sent_parent_proof as PARENT_PROOF
    recovered=[]
    rows=conn.execute(
        """SELECT e.*,g.id AS generation_id,g.suggested_subject
           AS original_generated_subject
           FROM email_outbox e
           LEFT JOIN email_followup_generation g ON g.outbox_id=e.id
           JOIN tasks t ON t.id=e.task_id
           WHERE (
                g.status='generated' OR
                (g.id IS NULL AND t.task_type='no_reply_followup'
                 AND e.ai_provider IN ('codex','http','antigravity')
                 AND e.ai_prompt_version=?
                 AND TRIM(COALESCE(e.ai_context_hash,''))<>'')
           )
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND e.approved_at IS NULL AND e.approved_content_hash IS NULL
             AND e.scheduled_at IS NULL AND e.sent_at IS NULL
             AND e.review_held_at IS NULL
             AND e.email_mcp_msgid IS NULL AND e.smtp_message_id IS NULL
             AND e.created_at=e.updated_at
             AND TRIM(COALESCE(e.in_reply_to,''))<>''
           ORDER BY e.created_at,e.id LIMIT ?""",
        (AIP.FOLLOWUP_PROMPT_VERSION,max(1,min(int(limit),100))),
    ).fetchall()
    for r in rows:
        mail=dict(r)
        if (not mail.get("content_hash")
                or EOS.compute_content_hash(mail)!=mail["content_hash"]):
            continue
        if conn.execute(
            """SELECT 1 FROM change_log WHERE entity='email_outbox'
               AND entity_id=? AND actor IN ('web','user') LIMIT 1""",
            (mail["id"],),
        ).fetchone():
            continue
        parent=conn.execute(
            """SELECT * FROM email_outbox
               WHERE customer_id=? AND smtp_message_id=?
                 AND status IN ('sent','sent_archive_failed')""",
            (mail["customer_id"],mail["in_reply_to"]),
        ).fetchall()
        if len(parent)!=1:
            continue
        subject=_verified_outbound_reply_subject(dict(parent[0]))
        if not subject or subject==mail.get("subject"):
            continue
        corrected={**mail,"subject":subject}
        if not PARENT_PROOF.exact_parent(conn,corrected):
            continue
        digest=EOS.compute_content_hash(corrected)
        stamp=now_str()
        cur=conn.execute(
            """UPDATE email_outbox SET subject=?,content_hash=?,updated_at=?
               WHERE id=? AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND approved_content_hash IS NULL
                 AND scheduled_at IS NULL AND sent_at IS NULL
                 AND review_held_at IS NULL AND email_mcp_msgid IS NULL
                 AND smtp_message_id IS NULL
                 AND created_at=updated_at AND content_hash=?""",
            (subject,digest,stamp,mail["id"],mail["content_hash"]),
        )
        if cur.rowcount!=1:
            raise RuntimeError("untouched_followup_subject_changed:"+mail["id"])
        if mail.get("generation_id"):
            conn.execute(
                """UPDATE email_followup_generation
                   SET suggested_subject=?,updated_at=?
                   WHERE id=? AND outbox_id=? AND status='generated'""",
                (subject,stamp,mail["generation_id"],mail["id"]),
            )
        SV.log_change(
            conn,"email_outbox",mail["id"],"subject",mail["subject"],subject,
            reason=("已核验真实历史发件 Message-ID、同一 Alex 邮箱及原文引用；"
                    "恢复 RFC 同线程 Re: 标题。保留正文与审批状态，不发送"),
            actor="lanjing_verified_thread_subject_repair",
        )
        recovered.append(mail["id"])
    return {"ok":True,"repaired":len(recovered),"items":recovered,
            "sent":False,"approved":False}


def reconcile_untouched_quote_followup_threads(conn, *, limit: int=12) -> dict:
    """Restore the actual sent-email thread on untouched, unapproved quote drafts.

    Never rewrite user-edited/held/approved/scheduled mail, or attach an
    unrelated customer's prior message. This does not send or approve.
    """
    repaired=[]
    rows=conn.execute(
        """SELECT e.* FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE t.task_type='opportunity_follow_quote_sample'
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND COALESCE(e.in_reply_to,'')=''
             AND e.approved_at IS NULL AND e.review_held_at IS NULL
             AND e.created_at=e.updated_at
           ORDER BY e.created_at,e.id LIMIT ?""",
        (max(1,min(int(limit),50)),),
    ).fetchall()
    for row in rows:
        mail=dict(row)
        task=conn.execute("SELECT * FROM tasks WHERE id=?",(mail["task_id"],)).fetchone()
        contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (mail["contact_id"],mail["customer_id"]),
        ).fetchone() if mail.get("contact_id") else None
        if not task or not contact or str(contact["email"] or "").strip().lower()!=str(
                mail["to_addr"] or "").strip().lower():
            continue
        if not mail.get("content_hash") or EOS.compute_content_hash(mail)!=mail["content_hash"]:
            continue
        parent=_linked_outbound_thread_parent(conn,dict(task),dict(contact))
        if not parent:
            continue
        thread_id,references=ERB.reply_thread_fields(parent)
        if not thread_id:
            continue
        new=dict(mail)
        new["body_text"]=ERB.build_reply_body(mail["body_text"],parent)
        new["body_html"]=ERB.build_reply_html(mail["body_text"],parent)
        new["in_reply_to"]=thread_id
        new["references_json"]=json.dumps(references,ensure_ascii=False)
        new["content_hash"]=EOS.compute_content_hash(new)
        new["updated_at"]=now_str()
        if conn.execute(
            """UPDATE email_outbox SET body_text=?,body_html=?,
               in_reply_to=?,references_json=?,content_hash=?,updated_at=?
               WHERE id=? AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND review_held_at IS NULL
                 AND created_at=updated_at AND content_hash=?
                 AND COALESCE(in_reply_to,'')=''""",
            (new["body_text"],new["body_html"],new["in_reply_to"],
             new["references_json"],new["content_hash"],new["updated_at"],
             mail["id"],mail["content_hash"]),
        ).rowcount==1:
            SV.log_change(
                conn,"email_outbox",mail["id"],"in_reply_to",
                mail["in_reply_to"],thread_id,
                reason=("只补全未修改、未审批的报价跟进草稿："
                        "真实已发同收件人原线程、可见引用和内容哈希；未发送"),
                actor="quote_followup_thread_reconciler")
            repaired.append(mail["id"])
    return {"ok":True,"repaired":len(repaired),"items":repaired,
            "sent":False,"approved":False}


def reconcile_edited_quote_followup_quotes(conn, *, limit: int=12) -> dict:
    """Repair approved-by-nobody quote follow-ups whose manual edit lost quote.

    Unlike the pristine-draft repair, this handles ONLY drafts whose existing
    RFC parent and ancestry already match a real sent mail to the same address.
    Preserve all user-authored text, CC, time and attachments; append the exact
    direct-parent quote, update content hash, retain awaiting approval, never
    hand anything to Email MCP.
    """
    repaired=[]
    rows=conn.execute(
        """SELECT e.* FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE t.task_type='opportunity_follow_quote_sample'
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND e.approved_at IS NULL AND e.review_held_at IS NULL
             AND TRIM(COALESCE(e.in_reply_to,''))<>''
           ORDER BY e.updated_at,e.id LIMIT ?""",
        (max(1,min(int(limit),100)),),
    ).fetchall()
    for raw in rows:
        mail=dict(raw)
        if not mail.get("content_hash") or mail["content_hash"]!=EOS.compute_content_hash(mail):
            continue
        task=conn.execute("SELECT * FROM tasks WHERE id=?",(mail["task_id"],)).fetchone()
        contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (mail["contact_id"],mail["customer_id"]),
        ).fetchone() if mail.get("contact_id") else None
        if not task or not contact:
            continue
        if str(contact["email"] or "").strip().casefold()!=str(mail["to_addr"] or "").strip().casefold():
            continue
        parent=_linked_outbound_thread_parent(conn,dict(task),dict(contact))
        if not parent:
            continue
        mid,refs=ERB.reply_thread_fields(parent)
        if mid!=str(mail["in_reply_to"] or "").strip():
            continue
        try:
            existing=json.loads(mail.get("references_json") or "[]")
        except (TypeError,ValueError):
            continue
        if not isinstance(existing,list) or not set(refs).issubset(set(existing)):
            continue
        if ERB.has_matching_parent_quote(mail["body_text"],mail["body_html"],parent):
            continue
        authored=ERB.editable_reply_text(mail["body_text"])
        if not authored.strip():
            continue
        rebuilt_text,rebuilt_html=ERB.append_parent_quote_preserving_existing(
            mail["body_text"],mail["body_html"],parent)
        updated={**mail,"body_text":rebuilt_text,"body_html":rebuilt_html}
        content_hash=EOS.compute_content_hash(updated)
        stamp=now_str()
        changed=conn.execute(
            """UPDATE email_outbox SET body_text=?,body_html=?,content_hash=?,
                updated_at=?
               WHERE id=? AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND review_held_at IS NULL
                 AND content_hash=? AND in_reply_to=?""",
            (rebuilt_text,rebuilt_html,content_hash,stamp,
             mail["id"],mail["content_hash"],mid),
        ).rowcount
        if changed:
            SV.log_change(
                conn,"email_outbox",mail["id"],"thread_quote",
                "missing_or_mismatched","restored",
                reason=("已保存的人工编辑内容不变；重新引用真正发出的父邮件；"
                        "刷新后须重新人工审核；不自动发信"),
                actor="quote_followup_thread_reconciler",
            )
            repaired.append(mail["id"])
    return {"ok":True,"repaired":len(repaired),"items":repaired,
            "sent":False,"approved":False}


def decode(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key in ("focus_products_json", "unsupported_products_json", "risk_flags_json"):
        d[key[:-5]] = _loads(d.get(key))
    try:
        d["provider_payload"] = json.loads(d.get("provider_payload_json") or "{}")
    except Exception:
        d["provider_payload"] = {}
    return d


def _obsolete_origin_only_review(existing: dict) -> bool:
    """Retry only the legacy lexical hold, preserving all genuine review gates.

    A newer run still performs fresh contact, reply, thread, DNC, budget and
    provider checks before creating an unapproved draft. Never reuse old copy.
    """
    return (existing.get("status") == "needs_review"
            and not existing.get("outbox_id")
            and existing.get("risk_flags") == ["missing_china_origin"])


# These are fixable copy problems, not permissions or evidence failures.
FOLLOWUP_COPY_REPAIR_FLAGS=frozenset({"repeated_product_list_in_followup",
                                    "followup_too_similar_to_latest_outbound"})
MAX_FOLLOWUP_COPY_REPAIRS=3


def followup_copy_repairable(existing):
    flags=set(existing.get("risk_flags") or [])
    return bool(existing.get("status")=="needs_review" and not existing.get("outbox_id")
                and flags and flags<=FOLLOWUP_COPY_REPAIR_FLAGS)


def followup_copy_repair_attempt(existing):
    payload=existing.get("provider_payload") or {}
    return int((payload.get("_followup_copy_repair") or {}).get("attempt") or 0)


def _followup_copy_repair(existing,task):
    if not existing or not followup_copy_repairable(existing):
        return None
    # Only ordinary unanswered follow-ups, not quote, sample, refusal, or
    # explicit no-send decisions. Legacy cadence tasks share this task type.
    if task.get("task_type") not in ("no_reply_followup","lanjing_development_followup"):
        return None
    payload=existing.get("provider_payload") or {}
    if payload.get("followup_decision") in ("research_first","defer"):return None
    attempt=followup_copy_repair_attempt(existing)+1
    if attempt>MAX_FOLLOWUP_COPY_REPAIRS:return None
    return {"attempt":attempt,"prior_risk_flags":list(existing["risk_flags"]),
            "objective":"Rewrite the previous rejected copy as a natural, distinct follow-up. "
            "Do not repeat the previous sent message verbatim or copy its phrasing. "
            "Keep or introduce concrete, buyer-relevant sellable grades, physical-form or "
            "application angles, or one practical sourcing/evaluation question grounded in "
            "verified evidence rather than stripping specifics into an empty check-in; "
            "no newly invented customer usage, stock, order, or purchasing evidence. "
            "Preserve the verified recipient, thread, facts, and existing approvals."}


def _verified_outbound_reply_subject(parent:dict)->str:
    """Reuse the real parent's exact subject for same-recipient replies.

    4192 and 4193 are transport versions, not new sales relationships.
    Provider-generated 'Follow-up from ...' titles must never fork an RFC
    reply carrying the original parent Message-ID.
    """
    original=str(parent.get("subject") or "").strip()
    base=re.sub(r"^(?:re\s*:\s*)+", "",original,flags=re.I).strip()
    return ("Re: "+base) if base else ""


def native_sender_history_safe(conn,customer_id:str,personal_sender:dict)->bool:
    """Check every historical active/send record against REAL sender identity.

    Verified old Alex 4192 emails without an internal account ID are valid.
    Foreign employees, missing SMTP proof, unarchived outcomes, and uncertain
    delivery remain unsafe even when they belong to the same customer.
    """
    if not personal_sender:
        return False
    import multi_sales_sent_parent_proof as PARENT_PROOF
    prior_rows=conn.execute("""SELECT * FROM email_outbox
        WHERE customer_id=? AND status IN
          ('sent','sent_archive_failed','scheduled','sending',
           'delivery_unconfirmed')
        AND (mailbox_account_id IS NULL OR mailbox_account_id<>?
             OR sales_owner_user_id IS NULL OR sales_owner_user_id<>?)
        ORDER BY id""",(customer_id,
                      personal_sender["mailbox_account_id"],
                      personal_sender["user_id"])).fetchall()
    for raw in prior_rows:
        prior=dict(raw)
        legacy_contact=(conn.execute(
            """SELECT id FROM contacts WHERE id=? AND customer_id=?
               AND LOWER(TRIM(email))=LOWER(TRIM(?))""",
            (prior.get("contact_id"),customer_id,
             prior.get("to_addr") or ""),
        ).fetchone() if prior.get("contact_id") else None)
        if (prior.get("mailbox_account_id") is None
                and legacy_contact
                and PARENT_PROOF.verified_legacy_alex_source(
                    conn,prior,customer_id=customer_id,
                    contact_id=prior["contact_id"],to_addr=prior["to_addr"],
                    owner_user_id=personal_sender["user_id"],
                    mailbox_account_id=personal_sender["mailbox_account_id"])):
            continue
        return False
    return True


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("followup")
def generate_for_task(
    conn, task_id: str, *, create_draft: bool = True,
    preferred_contact_id: str | None = None,
    allow_same_day_early_prepare: bool = False,
    expected_owner_user_id: str | None = None,
) -> dict[str, Any]:
    with _claim_inflight_task(task_id) as acquired:
        if not acquired:
            return {
                "status": "blocked",
                "block_reason": "generation_in_flight",
                "outbox_id": None,
                "created_draft": False,
                "reused": False,
                "provider_called": False,
            }
        return _generate_for_task_locked(
            conn, task_id,
            create_draft=create_draft,
            preferred_contact_id=preferred_contact_id,
            allow_same_day_early_prepare=allow_same_day_early_prepare,
            expected_owner_user_id=expected_owner_user_id,
        )


def _generate_for_task_locked(
    conn, task_id: str, *, create_draft: bool = True,
    preferred_contact_id: str | None = None,
    allow_same_day_early_prepare: bool = False,
    expected_owner_user_id: str | None = None,
) -> dict[str, Any]:
    raw_task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not raw_task:
        raise EmailFollowupError(f"task {task_id} not found")
    task = dict(raw_task)
    if expected_owner_user_id:
        ownership=conn.execute(
            "SELECT owner_user_id FROM customers WHERE id=?",
            (task["customer_id"],)).fetchone()
        if (not ownership or ownership[0] != expected_owner_user_id
                or task.get("assigned_user_id") not in (None,expected_owner_user_id)):
            raise EmailFollowupError("employee_followup_task_scope_mismatch")
    # Every multi-sales follow-up must resolve a real personal sender BEFORE
    # AI is invoked, not after generation when Alex's legacy prompt can leak.
    personal_sender = None
    import multi_sales_email_policy as MULTI_SALES_POLICY
    if MULTI_SALES_POLICY.multi_mode_enabled():
        import multi_sales_commercial_lane as PERSONAL_LANE
        personal_sender = PERSONAL_LANE.require_personal(conn,task_id)
    elif MULTI_SALES_POLICY.native_employee_drafts_enabled():
        import multi_sales_mailbox as PERSONAL_MAIL
        try:
            personal_sender = MULTI_SALES_POLICY.ai_sender_context(
                conn,task["customer_id"])
        except PERSONAL_MAIL.MailboxIdentityError as exc:
            raise EmailFollowupError("personal_draft_preflight_blocked:"+str(exc)) from exc
        if personal_sender:
            # A missing 4192 internal ID is not a different Alex sender.
            # The shared proof enforces exact durable SMTP/identity evidence.
            if not native_sender_history_safe(
                    conn,task["customer_id"],personal_sender):
                raise EmailFollowupError(
                    "personal_draft_foreign_thread_requires_handoff")
            if task.get("assigned_user_id") not in (None,personal_sender["user_id"]):
                raise EmailFollowupError("personal_draft_task_owner_mismatch")

    customer_row = conn.execute("SELECT * FROM customers WHERE id=?", (task["customer_id"],)).fetchone()
    if not customer_row:
        raise EmailFollowupError("customer not found")
    customer = dict(customer_row)
    existing = _existing_generation(conn, task_id)

    # A revoked/cancelled draft is audit history, not an active generation.
    # Preserve the old email_outbox row; detach its generation pointer only
    # after verifying both status fields. Every regular guard still runs.
    old_outbox_id = existing.get("outbox_id") if existing else None
    if old_outbox_id:
        old_outbox = conn.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id=?",
            (old_outbox_id,),
        ).fetchone()
        if old_outbox and (old_outbox['status'] == 'cancelled' or
                           old_outbox['approval_status'] == 'revoked'):
            existing = {**existing, 'outbox_id': None, 'status': 'retry_after_revocation'}
    ignore_outbox = existing.get("outbox_id") if existing else None
    blocker, anchor, contact = _block_reason(
        conn, task, customer, ignore_outbox_id=ignore_outbox,
        preferred_contact_id=preferred_contact_id,
        allow_same_day_early_prepare=allow_same_day_early_prepare,
        verified_employee_draft=bool(personal_sender),
        mailbox_account_id=(personal_sender or {}).get("mailbox_account_id"),
    )
    base_for_hash = {
        "task": {k: task.get(k) for k in ("id", "action", "due_date", "kind", "priority", "note", "event_id", "updated_at")},
        "customer": {k: customer.get(k) for k in ("id", "name", "country", "customer_type", "status", "excluded", "merged_into", "updated_at")},
        "anchor_at": anchor,
        "contact_id": contact.get("id") if contact else None,
        "preferred_contact_id": preferred_contact_id,
        "prompt_version": AIP.FOLLOWUP_PROMPT_VERSION,
    }
    pre_hash = _json_hash(base_for_hash)
    if blocker:
        if blocker=="sales_referral_prohibited":
            import sales_recipient_policy as SALES_ROUTE
            SALES_ROUTE.log_pre_provider(conn,lane="followup",customer_id=task["customer_id"],
                                         task_id=task["id"],contact_id=preferred_contact_id)
            _research_first_task(conn,task,blocker,{})
        gid = _upsert_state(
            conn, task=task, existing=existing, contact_id=contact.get("id") if contact else None,
            input_hash=pre_hash, anchor_at=anchor, status="blocked", block_reason=blocker,
            outbox_id=existing.get("outbox_id") if existing else None,
        )
        result = decode(conn.execute("SELECT * FROM email_followup_generation WHERE id=?", (gid,)).fetchone())
        result["reused"] = False
        return result

    if existing and existing.get("status") == "generated" and existing.get("outbox_id"):
        outbox = conn.execute("SELECT id FROM email_outbox WHERE id=?", (existing["outbox_id"],)).fetchone()
        if outbox:
            existing["reused"] = True
            return existing
    copy_repair=_followup_copy_repair(existing,task)
    if not copy_repair and existing and existing.get("status")=="failed":
        prior=(existing.get("provider_payload") or {}).get("_followup_copy_repair")
        if isinstance(prior,dict) and prior.get("attempt",0)<MAX_FOLLOWUP_COPY_REPAIRS:
            copy_repair={**prior,"attempt":int(prior["attempt"])+1}
        elif isinstance(prior,dict) and int(prior.get("attempt") or 0)>=MAX_FOLLOWUP_COPY_REPAIRS:
            return {**existing,"status":"needs_review","requires_human":True,
                    "block_reason":"followup_copy_repair_exhausted:provider_failure",
                    "risk_flags":prior.get("prior_risk_flags") or [],
                    "created_draft":False}
    if (existing and existing.get("status") == "needs_review"
            and not _obsolete_origin_only_review(existing) and not copy_repair):
        existing["reused"] = True
        return existing
    # The chosen same-thread recipient must pass QEV BEFORE provider input
    # assembly or any AI copy/review. Persist a neutral verification wait;
    # this is NOT a paid Provider error and not a permanent contact ban.
    import quickemailverification_service as QEV
    if QEV.required():
        pre=QEV.gate(conn,contact.get("email"),
                     customer_id=task["customer_id"],
                     contact_id=contact.get("id"),lane="followup")
        if not pre["allowed"]:
            gid=_upsert_state(
                conn,task=task,existing=existing,contact_id=contact["id"],
                input_hash=pre_hash,anchor_at=anchor,status="blocked",
                block_reason=pre["reason"],outbox_id=None)
            result=decode(conn.execute(
                "SELECT * FROM email_followup_generation WHERE id=?",
                (gid,)).fetchone())
            result["reused"]=False
            result["created_draft"]=False
            result["provider_called"]=False
            return result

    approval_budget = None
    if create_draft and not (existing or {}).get("outbox_id"):
        approval_budget = ABS.check(conn, "email",customer_id=task["customer_id"])
        if not approval_budget["allowed"]:
            if copy_repair:
                # Capacity is temporary. Preserve the rejected result, its
                # correction attempt and audit; do not replace it with an
                # empty blocked record.
                return {**existing,"status":"blocked","created_draft":False,
                        "block_reason":"approval_cap_reached:"+str(approval_budget.get("block_reason") or "unknown"),
                        "approval_budget":approval_budget}
            gid = _upsert_state(
                conn,
                task=task,
                existing=existing,
                contact_id=contact["id"] if contact else None,
                input_hash=pre_hash,
                anchor_at=anchor,
                status="blocked",
                block_reason=(
                    "approval_cap_reached:"
                    + str(approval_budget.get("block_reason") or "unknown")
                ),
                outbox_id=None,
            )
            result = decode(conn.execute(
                "SELECT * FROM email_followup_generation WHERE id=?", (gid,)
            ).fetchone())
            result["reused"] = False
            result["created_draft"] = False
            result["approval_budget"] = approval_budget
            return result

    allowed = EAIS._allowed_products(conn)
    account_id=(personal_sender or {}).get("mailbox_account_id")
    history = EAIS._recent_history(conn, task["customer_id"], None,account_id)
    if account_id:
        import ai_mailbox_history_scope as HISTORY_SCOPE
        verified=HISTORY_SCOPE.scoped_history(
            conn,task["customer_id"],personal_sender["user_id"],account_id)
        existing_ids={h["id"] for h in history}
        extra_ids=[x for x in (verified or {}).get("event_ids",[])
                   if x not in existing_ids]
        if extra_ids:
            markers=",".join("?" for _ in extra_ids)
            for old in conn.execute(
                """SELECT e.id,e.channel,e.direction,e.event_type,e.occurred_at_bj,
                          e.subject,e.summary,e.body,e.related_products,e.outcome
                   FROM events e WHERE e.customer_id=? AND e.id IN ("""
                +markers+")",(task["customer_id"],*extra_ids)):
                item=dict(old)
                item["body"]=str(item.get("body") or "")
                item["summary"]=str(item.get("summary") or "")
                item["related_products"]=_loads(item.get("related_products"))
                history.append(item)
        history.sort(key=lambda r:(
            str(r.get("occurred_at_bj") or ""),str(r.get("id") or "")),reverse=True)
    latest = _latest_outbound(conn, task["customer_id"],account_id)
    if not latest:
        latest=next((h for h in history
                     if h.get("channel")=="email" and h.get("direction")=="out"),None)
    focus = _focus_products(conn, task, history, allowed, account_id)
    memory = _followup_memory(
        conn, task, history=history, focus_products=focus,
        mailbox_account_id=account_id,
    )
    sent_intent_history=COMMERCIAL_INTENT.sent_history(
        conn,task["customer_id"],contact.get("email"),account_id)
    commercial_pre=COMMERCIAL_INTENT.pre_decision(sent_intent_history,task,memory)
    # This is an advisory decision, not a compulsory pre-draft rejection.
    # A research-capable AI may discover a substantiated NEW technical angle
    # even after repeated referral requests. The independent post-draft check
    # decides whether that draft actually advances the conversation.
    company_context = LBC.provider_context(conn, technical=bool(focus))
    if personal_sender:
        # The Lanjing catalogue/company identity is shared, but an employee's
        # personal sender, phone and signature are never borrowed from Alex.
        company_context["company"] = {
            **company_context["company"],
            "sender_name":personal_sender["sender_display_name"],
            "sender_email":personal_sender["sender_email"],
            "sender_tel":"",
            "sender_whatsapp":"",
        }
    from contact_identity_policy import load_customer_contacts, recipient_context
    fup_customer_contacts = load_customer_contacts(conn, customer.get("id"))
    fup_identity = recipient_context(
        contact,
        customer_contacts=fup_customer_contacts,
        company_name=customer.get("name"),
    )
    context = {
        "task": {
            "id": task["id"], "action": task.get("action"), "due_date": task.get("due_date"),
            "priority": task.get("priority"), "note": str(task.get("note") or ""),
            "task_type": task.get("task_type"), "source_event_id": task.get("source_event_id") or task.get("event_id"),
            "anchor_at": anchor,
        },
        "customer": {
            "id": customer["id"], "name": customer.get("name"), "country": customer.get("country"),
            "customer_type": customer.get("customer_type"), "status": customer.get("status"),
            "profile_excerpt": str(customer.get("profile_md") or ""),
        },
        "contact": {
            "id": contact["id"], "name": contact.get("name"), "role": contact.get("role"),
            "role_class": contact.get("role_class"), "email": contact.get("email"),
            "identity_and_greeting": fup_identity,
        },
        "latest_outbound": latest or {},
        "recent_history": history,
        "followup_memory": memory,
        "verified_sent_intent_history": commercial_pre["history"],
        "followup_pre_decision":commercial_pre["decision"],
        "focus_products": focus,
        "luoke_business_context": company_context,
        "personal_sender": ({
            "display_name":personal_sender["sender_display_name"],
            "email":personal_sender["sender_email"],
            "account_id":personal_sender["mailbox_account_id"],
        } if personal_sender else None),
        "allowed_products": [{
            "code": p.get("code"), "name": p.get("name"), "cas": p.get("cas"),
            "category": p.get("category"), "applications": p.get("applications"),
            "aliases": EAIS._aliases(p.get("aliases")), "source": p.get("source"),
        } for p in allowed],
        "constraints": {
            "rules": [
                "Write a natural, warm, polished and respectful business-to-business English follow-up, not a CRM status notice. Be concise but not abrupt.",
                "Choose the opening, length and detail for this exchange; avoid stock greetings, invented familiarity and mechanical copies of prior messages.",
                "A verified quotation date or grade may help recognition; include only what the present conversation needs.",
                "Use followup_memory as the explicit conversation memory: first_outbound, customer_replies, previous_attempts, asked_topics, current_purpose and product_evidence.",
                "First use verified_sent_intent_history to judge the full sequence of business requests, not just the latest subject or word similarity. A first concise reminder is legitimate without new evidence; multiple unanswered procurement referrals to the same gateway are not a reason for another paraphrase. Research a real new angle or defer instead.",
                "No fixed new-product/new-evidence quota: make a commercial judgement based on relevance, previous attempts, recipient and genuinely useful next step.",
                "Adapt the follow-up to previous_attempts and customer_replies; do not reset the conversation as if this were first contact.",
                "Do not invent prices, specifications, certifications, stock, lead time, test results or customer facts.",
                "Only mention products from allowed_products; focus_products are suggestions, not a required list.",
                "Do not claim direct equivalence or 100% replacement without verified evidence.",
                "Identify " + LBC.COMPANY["short_name"] + " as a China-based sourcing company where relevant, especially on first introduction. In an ongoing email thread the signature already identifies the sender; do not add redundant phrases like 'our offer from [company] in China'.",
                ("The sender identity is " + personal_sender["sender_display_name"]
                 + " (" + personal_sender["sender_email"]
                 + "); if first-person identification is used, identify only this employee and do not impersonate Alex Li or another colleague."
                 if personal_sender else
                 "The sender identity is Alex Li (" + LBC.COMPANY["sender_email"]
                 + "); if first-person identification is used, identify only as Alex Li and never as Iris or another sender."),
                "Request referral only if finding the responsible contact is the actual objective; answer this recipient's own questions directly.",
                "If this is a bounce-recovery task using a different contact, write it as a fresh message to that contact; do not imply they saw the bounced email and do not use a Re: thread subject.",
                "The result will require human approval; never claim it was sent.",
            ]
        },
    }
    if str(task.get("task_type") or "") == "referral_followup":
        source_event_id = str(task.get("source_event_id") or task.get("event_id") or "").strip()
        source_event = None
        if source_event_id:
            source_scope,source_args=_personal_event_scope(account_id)
            row = conn.execute(
                """SELECT e.id,e.channel,e.direction,e.event_type,e.occurred_at_bj,
                          e.subject,e.summary,e.body,e.outcome
                   FROM events e WHERE e.id=? AND e.customer_id=?"""+source_scope,
                (source_event_id, task["customer_id"],*source_args),
            ).fetchone()
            if row:
                source_event = dict(row)
                source_event["body"] = str(source_event.get("body") or "")
                source_event["summary"] = str(source_event.get("summary") or "")
        context["referral_context"] = {
            "source_event": source_event or {},
            "referred_contact": context["contact"],
            "evidence_rule": (
                "Treat the source event/task referral evidence as the only authority that this contact was referred. "
                "Do not invent who referred whom, a job title, purchasing authority, or an existing relationship."
            ),
        }
        context["constraints"]["rules"].extend([
            "This is the first outbound message to a newly referred contact, not a follow-up thread with that recipient.",
            "Write a fresh subject and never use Re: or imply this recipient saw the earlier email/WhatsApp exchange.",
            "Use the verified referral_context to explain the introduction briefly; do not invent the referrer's name or the referred contact's authority.",
            ("If the referred contact's role is unknown, ask whether they handle raw-material purchasing/technical evaluation or can route "
             + (personal_sender["sender_display_name"] if personal_sender else "Alex")
             + " to the correct colleague."),
            "Keep this referral first-contact concise; do not repeat the full product catalog or more than the few evidence-supported focus products.",
        ])

    opportunity_types = {
        "opportunity_clarify_need", "opportunity_follow_quote_sample",
        "opportunity_trial_feedback", "opportunity_resolve_terms",
        "opportunity_contact_followup",
    }
    if str(task.get("task_type") or "") in opportunity_types and task.get("opportunity_id"):
        opp = OPS.get_opportunity(conn, task["opportunity_id"])
        allowed_codes = {str(x).upper() for x in (opp.get("product_codes") or [])}
        if allowed_codes:
            context["allowed_products"] = [
                p for p in context.get("allowed_products") or []
                if str(p.get("code") or "").upper() in allowed_codes
            ]
            context["focus_products"] = [
                x for x in context.get("focus_products") or []
                if str(x).upper() in allowed_codes
            ]
        else:
            context["allowed_products"] = []
            context["focus_products"] = []
        objective = {
            "opportunity_clarify_need": "clarify_need",
            "opportunity_follow_quote_sample": "follow_quote_sample",
            "opportunity_trial_feedback": "collect_trial_feedback",
            "opportunity_resolve_terms": "resolve_terms",
            "opportunity_contact_followup": "no_reply_followup",
        }.get(str(task.get("task_type") or ""), "follow_up")
        context["opportunity_context"] = {
            "id": opp["id"], "stage": opp.get("stage"), "objective": objective,
            "title": opp.get("title"), "product_codes": opp.get("product_codes") or [],
            "application": opp.get("application"), "demand_summary": opp.get("demand_summary"),
            "commercial_context": opp.get("commercial_context"),
        }
        if objective=="follow_quote_sample":
            verified_quote=_confirmed_quotation_reference(
                conn,task["customer_id"],task["opportunity_id"],account_id)
            if verified_quote:
                allowed={str(p.get("code") or "").upper() for p in context["allowed_products"]}
                verified_quote["product_codes"]=[
                    x for x in verified_quote["product_codes"]
                    if str(x).upper() in allowed
                ]
                context["confirmed_quotation_reference"]=verified_quote
        context["constraints"]["rules"].extend([
            "This is an existing CRM Opportunity stage action. Advance only opportunity_context.objective.",
            "For clarify_need, ask only for the missing practical requirement; do not claim a need is already confirmed.",
            "For follow_quote_sample, mention quote/sample/document facts only when present in followup_memory/recent_history/quoted_products.",
            "For follow_quote_sample, distinguish a first unanswered quote from a buyer who explicitly said they are evaluating or requested time. Respect their requested interval. Do not ask again immediately whether they have reviewed the quote.",
            "For a later recontact after evaluation, prioritize a concrete reason relevant to the exact quoted grades: a genuinely updated verified quotation, material change in terms, documented technical support, sample evaluation options, or a practical upcoming purchase-planning question. If current pricing is unavailable, recommend internally rechecking supplier terms rather than inventing a lower price or another binding offer. If no useful reason exists, use the existing defer/research_first decision instead of generic checking-in.",
            "Use confirmed_quotation_reference only when present; never invent dates, grades or a relationship. A brief first unanswered quote reminder is reasonable; avoid repeating it after the buyer has already explained their evaluation status.",
            "Referral to procurement is optional and conditional: if the recipient already handles buying or is a known purchaser, do not ask them to locate a purchasing colleague; if the owner is uncertain, politely ask to be put in touch with whoever handles these items.",
            "Never invent a quotation validity period or imply previously quoted prices remain binding/current. Do not repeat quoted prices or change grades, packing, FOB terms or quantities in a follow-up. If the buyer asks about validity or is ready to place an order, first confirm current terms with the supplier.",
            "For collect_trial_feedback, request factual evaluation feedback and never imply the test succeeded.",
            "For resolve_terms, never invent or change price, quantity, Incoterm, lead time, payment term, stock or availability.",
            "For no_reply_followup, keep the message short and do not repeat a product list.",
            "Prioritize opportunity_context.product_codes and allowed_products, but these are not an exclusive "
            "supplier-SKU whitelist. A different genuine Lanjing catalogue grade may be introduced as OUR "
            "option if clearly relevant; do not rewrite buyer quotations, commitments or claims of use.",
        ])

    # Follow-up must continue the existing thread and its focus; never switch
    # to a random high-scoring catalogue item from a different sales stage.
    import buyer_product_decision_service as BUYER_DECISION
    import first_touch_evidence_brief as FIRST_EVIDENCE
    focus_codes={str(x).upper() for x in (context.get("focus_products") or [])}
    current_offers=[x for x in (context.get("allowed_products") or [])
                    if str(x.get("code") or "").upper() in focus_codes]
    try:
        official=FIRST_EVIDENCE.from_research(
            conn,customer["id"],customer.get("domain"))
    except Exception:
        # Evidence advice is optional; never strand an ordinary D7 follow-up
        # because the old company-research table is absent or temporarily bad.
        official={}
    context["buyer_product_decision"]=BUYER_DECISION.decide(
        conn,customer,current_offers,
        official_evidence=official.get("evidence"),
        application_fit_options=official.get("application_fit_products"),
        stage="followup",include_unoffered=False)
    context["constraints"]["rules"].append(
        "buyer_product_decision is an advisory comparison limited to products "
        "already discussed or tied to this task. Answer the buyer's latest "
        "request, quotation or sample obligation before introducing any "
        "product. Do not replace an existing thread's subject, claim historical "
        "imports mean current orders, or add unrelated grades. No purchase "
        "evidence is needed to send a legitimate D7 no-reply follow-up.")
    if copy_repair:
        context["followup_copy_repair"]=copy_repair
    input_hash = _json_hash({"prompt_version": AIP.FOLLOWUP_PROMPT_VERSION, "context": context})

    try:
        # The ordinary Opportunity/Task worker is the primary follow-up lane.
        # The quote replacement helper is NOT the only V3 writer entrypoint.
        import ai_writing_correspondence_adapter as THREE_LAYER_REPLY
        parent=_linked_outbound_thread_parent(
            conn,task,contact,personal_sender=personal_sender)
        thread_subject=_verified_outbound_reply_subject(parent) if parent else None
        if parent and not thread_subject:
            raise EmailFollowupError("verified_parent_missing_subject")
        route_trace={}
        if conn.in_transaction:
            conn.commit()
        raw=THREE_LAYER_REPLY.generate(
            conn,task["customer_id"],contact.get("id"),context,
            lane="followup",legacy_provider=AIP.generate_followup,
            thread_subject=thread_subject,trace=route_trace)
        raw["_three_layer_trace"]=route_trace
        if copy_repair:raw["_followup_copy_repair"]=copy_repair
        normalized = _normalize(raw, context)
        commercial_post=COMMERCIAL_INTENT.assess_draft(
            sent_intent_history,task,memory,normalized["body"])
        raw["_commercial_quality_review"]={"deterministic":commercial_post}
        # Commercial intent advisories stay in audit/review metadata instead of
        # blocking draft creation or firing a redundant second paid AI call.
        if parent:
            normalized={**normalized,"subject":thread_subject}
        context["buyer_product_final_decision"]=(
            BUYER_DECISION.reconcile_model_choice(
                context.get("buyer_product_decision"),
                {**raw,"focus_products":normalized.get("focus_products") or []},
                subject=normalized.get("subject"),body=normalized.get("body"),
                allowed_products=context.get("allowed_products")))
        NS.resolve_notification(conn, f"email-followup-ai:{task['id']}")
    except AIP.ProviderQuotaError:
        raise
    except (AIP.EmailAIError,ValueError) as e:
        gid = _upsert_state(
            conn, task=task, existing=existing, contact_id=contact["id"],
            input_hash=input_hash, anchor_at=anchor, status="failed",
            block_reason=None, error=str(e), focus_products=focus,
            provider_payload={"_followup_copy_repair":copy_repair} if copy_repair else None,
            outbox_id=existing.get("outbox_id") if existing else None,
        )
        NS.upsert_notification(
            conn,
            dedupe_key=f"email-followup-ai:{task['id']}",
            kind="agent_ai_failure",
            severity="error",
            title="AI Email 跟进生成失败",
            body=(
                f"客户：{customer.get('name') or customer.get('id')}；"
                f"待办：{task['id']}；Provider：{AIP.current_mode()}；{e}。"
                "系统未创建新的发送草稿。"
            ),
            customer_id=task.get("customer_id"),
        )
        raise EmailFollowupError(str(e)) from e

    wants_research=(
        normalized["followup_decision"] in ("research_first","defer")
        and bool(normalized["decision_reason"])
        and str(task.get("task_type") or "") in
            {"no_reply_followup","lanjing_development_followup"}
    )
    status = ("blocked" if wants_research else
              "needs_review" if normalized["risk_flags"] else "generated")
    outbox_id = existing.get("outbox_id") if existing else None
    research_reason = (
        normalized["decision_reason"]
        if normalized["decision_reason"]
        else (commercial_post["reason"] if commercial_post.get("decision") == "research_first" else "research_first")
    )
    budget_block_reason = ("commercial_research_first:" + research_reason
                           if wants_research else None)
    if status=="needs_review":
        budget_block_reason="followup_review_required:"+",".join(normalized["risk_flags"])[:500]
    if wants_research and create_draft:
        _research_first_task(conn,task,budget_block_reason,commercial_pre["history"])
    if create_draft and status == "generated" and not outbox_id:
        try:
            outbox_id = _create_draft(
                conn, task, contact, normalized,
                provider_meta=raw.get("_provider_audit") or {},
                ai_context_hash=input_hash,
                not_before_beijing=(
                    task.get("due_date") if allow_same_day_early_prepare else None
                ),
                expected_employee_sender=personal_sender,
                buyer_product_decision=context.get("buyer_product_final_decision"),
            )
        except ABS.ApprovalBudgetExceeded as exc:
            approval_budget = exc.result
            status = "blocked"
            budget_block_reason = (
                "approval_cap_reached:"
                + str(approval_budget.get("block_reason") or "unknown")
            )

    gid = _upsert_state(
        conn, task=task, existing=existing, contact_id=contact["id"],
        input_hash=input_hash, anchor_at=anchor, status=status,
        block_reason=budget_block_reason,
        summary=normalized["summary"], focus_products=normalized["focus_products"],
        unsupported_products=normalized["unsupported_products"],
        subject=normalized["subject"], body=normalized["body"],
        risks=normalized["risk_flags"], confidence=normalized["confidence"],
        provider_payload=raw, outbox_id=outbox_id,
    )
    result = decode(conn.execute("SELECT * FROM email_followup_generation WHERE id=?", (gid,)).fetchone())
    result["created_draft"] = bool(outbox_id and not (existing or {}).get("outbox_id"))
    if wants_research and create_draft:
        # Persist the canonical blocked-generation audit, but tell the General
        # Task Worker that a deliberate research transition (not a Provider
        # failure) has just occurred.  It will release the claimed task idle.
        result["status"]="research_first"
        result["requires_human"]=False
        result["commercial_review"]=raw.get("_commercial_quality_review")
    if approval_budget is not None:
        result["approval_budget"] = approval_budget
    return result


def pre_send_followup_errors(conn, outbox_id: str, *, action: str | None = None) -> list[str]:
    """Extra fail-closed checks for a phase-9 generated draft at dispatch time."""
    gen = conn.execute(
        "SELECT * FROM email_followup_generation WHERE outbox_id=?", (outbox_id,)
    ).fetchone()
    if not gen:
        return []
    gen = dict(gen)
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (gen["task_id"],)).fetchone()
    if not task_row:
        return ["半自动跟进来源待办不存在"]
    task = dict(task_row)
    customer_row = conn.execute("SELECT * FROM customers WHERE id=?", (task["customer_id"],)).fetchone()
    if not customer_row:
        return ["半自动跟进关联客户不存在"]
    # Generation-time contact ambiguity is no longer relevant after the user
    # approved an exact recipient. Validate the frozen To/contact binding and
    # recheck that recipient; never choose a different mailbox at dispatch.
    outbox_row = conn.execute(
        "SELECT * FROM email_outbox WHERE id=?", (outbox_id,),
    ).fetchone()
    if not outbox_row:
        return ["半自动跟进邮件记录不存在"]
    outbox = dict(outbox_row)
    import sales_recipient_policy as SALES_ROUTE
    route_errors=SALES_ROUTE.errors(conn,outbox)
    if route_errors:return route_errors
    # A generated employee same-recipient RFC reply must prove BOTH the
    # original subject and the physical archived sender/quoted parent.
    # In-Reply-To alone is not sufficient to retain a recipient's thread.
    if (outbox.get("in_reply_to") and not outbox.get("reply_to_inbound_id")
            and outbox.get("mailbox_account_id")):
        import multi_sales_sent_parent_proof as PARENT_PROOF
        if not PARENT_PROOF.exact_parent(conn,outbox):
            return ["已关联历史 Message-ID，但主题、发件身份或原邮件引用校验不一致；"
                    "禁止批准或发送，请由 CRM 修复同一线程草稿"]
    if (outbox.get("customer_id") != task["customer_id"]
            or gen.get("customer_id") != task["customer_id"]
            or outbox.get("task_id") != task["id"]):
        return ["半自动跟进关联客户或待办不一致"]
    approved_contact_id = str(outbox.get("contact_id") or "").strip()
    generated_contact_id = str(gen.get("contact_id") or "").strip()
    if (approved_contact_id and generated_contact_id
            and approved_contact_id != generated_contact_id):
        return ["半自动跟进生成联系人与审批邮件联系人不一致"]
    selected_contact_id = approved_contact_id or generated_contact_id or None
    if selected_contact_id:
        selected_row = conn.execute(
            "SELECT id,customer_id,email FROM contacts WHERE id=?",
            (selected_contact_id,),
        ).fetchone()
        to_addresses = [
            addr.strip().lower()
            for _, addr in getaddresses([str(outbox.get("to_addr") or "")])
            if addr.strip()
        ]
        if (not selected_row
                or selected_row["customer_id"] != task["customer_id"]
                or len(to_addresses) != 1
                or to_addresses[0] != str(selected_row["email"] or "").strip().lower()):
            return ["半自动跟进收件地址与原审核联系人不一致，需重新核对并审批"]
    blocker, _, selected_contact = _block_reason(
        conn, task, dict(customer_row), ignore_outbox_id=outbox_id,
        preferred_contact_id=selected_contact_id,
    )
    if not blocker and selected_contact_id and (
        not selected_contact or selected_contact["id"] != selected_contact_id
    ):
        return ["半自动跟进所选联系人未通过当前发送资格校验"]
    if blocker == "task_not_due" and action in {"schedule", "send_now_expired"}:
        scheduled_for = str(outbox.get("send_at_beijing") or "").strip()
        due = str(task.get("due_date") or "").strip()
        manual_time_change = conn.execute(
            """SELECT changed_at,actor FROM change_log
               WHERE entity='email_outbox' AND entity_id=? AND field='send_at_beijing'
                 AND actor IN ('web','user')
               ORDER BY id DESC LIMIT 1""",
            (outbox_id,),
        ).fetchone()
        human_override = bool(
            outbox
            and outbox["approval_status"] == "approved"
            and outbox["content_hash"]
            and outbox["content_hash"] == outbox["approved_content_hash"]
            and outbox["approved_at"]
            and outbox["approved_by"] not in (None, "", "system")
            and manual_time_change
            and manual_time_change["changed_at"]
            and str(outbox["approved_at"]) >= str(manual_time_change["changed_at"])
        )
        # Creating a durable future schedule before the Task is due is safe only
        # when the actual send time is not earlier than the Task's due time,
        # unless the user explicitly changed the send time and re-approved the
        # resulting content-hash-bound version. That human decision overrides
        # the cadence due_date, while all other live business guards still run.
        if human_override or (
            action == "schedule" and scheduled_for and due and scheduled_for[:16] >= due[:16]
        ):
            blocker = None
    if blocker:
        return [f"半自动跟进发送前复核未通过：{blocker}"]
    if gen.get("status") != "generated":
        return [f"半自动跟进生成状态不是 generated（当前 {gen.get('status')}）"]
    return []
