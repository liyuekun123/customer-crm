"""Conservative CRM ingestion for ordinary inbound email (phase 7).

No AI classification and no automatic reply are performed here. Matching order:
In-Reply-To -> References -> exact contacts.email -> unique recipient+subject fallback.
Domain/signature inference is intentionally not used for automatic association.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from email.utils import getaddresses
from typing import Any

from db import IdGen, now_str
import search as S
import services as SV
import inbound_reply_task_service as IRT
import reply_draft_context_guard as RDG
import luoke_business_context as LBC
from taxonomy import STATUSES


_SOURCE = "Email MCP IMAP回复同步"
_INTERNAL_EMAIL_DOMAINS = {
    x.strip().lower().lstrip("@")
    for x in str(os.environ.get("CRM_INTERNAL_EMAIL_DOMAINS") or "luokechem.com,lanjingchemical.com").split(",")
    if x.strip()
}
_REPLY_PREFIX = re.compile(
    r"^(?:(?:re|fw|fwd|aw|sv|答复|回复|转发)\s*:\s*)+",
    re.I,
)


def _email(value: Any) -> str:
    return str(value or "").strip().lower()

def _is_internal_sender(value: Any) -> bool:
    sender = _email(value)
    if "@" not in sender:
        return False
    return sender.rsplit("@", 1)[1] in _INTERNAL_EMAIL_DOMAINS



def _mid(value: Any) -> str:
    raw = str(value or "").strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1].strip()
    return raw.lower()


def _subject(value: Any) -> str:
    s = str(value or "").strip()
    while True:
        newer = _REPLY_PREFIX.sub("", s).strip()
        if newer == s:
            break
        s = newer
    return re.sub(r"\s+", " ", s).lower()


def _recipients(row: dict[str, Any]) -> set[str]:
    return {
        addr.strip().lower()
        for _, addr in getaddresses([
            str(row.get("to_addr") or ""),
            str(row.get("cc") or ""),
        ])
        if addr and addr.strip()
    }


def _best_contact(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rows:
        return None
    return sorted(
        rows,
        key=lambda r: (
            0 if r.get("is_primary") else 1,
            0 if r.get("is_fallback") else 1,
            str(r.get("id") or ""),
        ),
    )[0]


def _contacts_by_sender(conn, sender: str) -> list[dict[str, Any]]:
    if not sender:
        return []
    return [
        dict(r) for r in conn.execute(
            """SELECT ct.*, c.merged_into, c.excluded
               FROM contacts ct
               JOIN customers c ON c.id=ct.customer_id
               WHERE lower(COALESCE(ct.email,''))=?""",
            (sender,),
        )
    ]


def _thread_candidates(conn, message_id: str) -> list[dict[str, Any]]:
    needle = _mid(message_id)
    if not needle:
        return []

    out: list[dict[str, Any]] = []
    for r in conn.execute(
        """SELECT * FROM email_outbox
           WHERE COALESCE(smtp_message_id,'')<>''
             AND status IN ('sent','sent_archive_failed')
           ORDER BY sent_at DESC, id DESC"""
    ):
        row = dict(r)
        if _mid(row.get("smtp_message_id")) == needle:
            out.append({
                "customer_id": row["customer_id"],
                "outbox_id": row["id"],
                "outbound_event_id": row.get("crm_event_id"),
                "task_id": row.get("task_id"),
                "source": "outbox",
            })

    for r in conn.execute(
        """SELECT id,customer_id,contact_id,message_id
           FROM events
           WHERE channel='email' AND direction='out'
             AND COALESCE(message_id,'')<>''"""
    ):
        row = dict(r)
        if _mid(row.get("message_id")) == needle:
            out.append({
                "customer_id": row["customer_id"],
                "outbox_id": None,
                "outbound_event_id": row["id"],
                "task_id": None,
                "source": "event",
            })
    return out


def _unique_thread_match(conn, ids: list[str], method: str) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    for ref in ids:
        candidates.extend(_thread_candidates(conn, ref))
    if not candidates:
        return None
    customers = {x["customer_id"] for x in candidates}
    if len(customers) != 1:
        return {
            "status": "ambiguous", "method": method,
            "reason": f"{method} maps to multiple customers",
        }
    # Prefer an outbox candidate because it preserves task/outbox linkage.
    chosen = sorted(
        candidates,
        key=lambda x: (0 if x.get("outbox_id") else 1, 0 if x.get("task_id") else 1),
    )[0]
    return {"status": "applied", "method": method, **chosen}


def _match(conn, item: dict[str, Any]) -> dict[str, Any]:
    if item.get("kind") == "mailbox_only":
        return {"status": "mailbox_only", "method": item.get("reason") or "non_customer_mail",
                "reason": "Mailbox record only; never customer progress or an AI reply candidate"}
    sender = _email(item.get("from_addr"))
    if _is_internal_sender(sender):
        return {
            "status": "unmatched", "method": "internal_sender",
            "reason": "internal Luoke sender is not a customer reply",
        }
    sender_contacts = _contacts_by_sender(conn, sender)
    sender_customers = {r["customer_id"] for r in sender_contacts}

    in_reply_to = str(item.get("in_reply_to") or "").strip()
    if in_reply_to:
        match = _unique_thread_match(conn, [in_reply_to], "in_reply_to")
        if match:
            if match["status"] == "applied" and sender_customers:
                if sender_customers != {match["customer_id"]}:
                    return {
                        "status": "ambiguous", "method": "in_reply_to",
                        "reason": "thread customer conflicts with exact sender contact",
                    }
                match["contact_id"] = _best_contact(sender_contacts).get("id")
            else:
                match["contact_id"] = None
            return match

    refs = [str(x) for x in (item.get("references") or []) if str(x).strip()]
    if refs:
        # Most recent References values are normally at the end.
        match = _unique_thread_match(conn, list(reversed(refs)), "references")
        if match:
            if match["status"] == "applied" and sender_customers:
                if sender_customers != {match["customer_id"]}:
                    return {
                        "status": "ambiguous", "method": "references",
                        "reason": "thread customer conflicts with exact sender contact",
                    }
                match["contact_id"] = _best_contact(sender_contacts).get("id")
            else:
                match["contact_id"] = None
            return match

    if sender_contacts:
        if len(sender_customers) == 1:
            best = _best_contact(sender_contacts)
            return {
                "status": "applied", "method": "from",
                "customer_id": best["customer_id"], "contact_id": best["id"],
                "outbox_id": None, "outbound_event_id": None, "task_id": None,
            }
        return {
            "status": "ambiguous", "method": "from",
            "reason": "exact sender email exists under multiple customers",
        }

    # Narrow fallback: the sender must be an actual recipient of a sent CRM email
    # and the normalized subject must match exactly after removing reply prefixes.
    subject = _subject(item.get("subject"))
    if sender and subject:
        candidates = []
        for r in conn.execute(
            """SELECT * FROM email_outbox
               WHERE status IN ('sent','sent_archive_failed')
               ORDER BY sent_at DESC, id DESC"""
        ):
            row = dict(r)
            if sender in _recipients(row) and _subject(row.get("subject")) == subject:
                candidates.append(row)
        if len(candidates) == 1:
            row = candidates[0]
            return {
                "status": "applied", "method": "recipient_subject",
                "customer_id": row["customer_id"], "contact_id": None,
                "outbox_id": row["id"], "outbound_event_id": row.get("crm_event_id"),
                "task_id": row.get("task_id"),
            }
        if len(candidates) > 1:
            return {
                "status": "ambiguous", "method": "recipient_subject",
                "reason": "recipient+subject matches multiple outbound messages",
            }

    return {
        "status": "unmatched", "method": None,
        "reason": "no In-Reply-To/References/exact sender/unique recipient+subject match",
    }


def _transport_id(folder: str, validity: str, uid: str) -> str:
    raw = f"{folder}\n{validity}\n{uid}".encode("utf-8")
    return "INB-" + hashlib.sha256(raw).hexdigest()[:20]


def _source_hash(folder: str, validity: str, uid: str, message_id: str) -> str:
    raw = f"email-inbound\n{folder}\n{validity}\n{uid}\n{_mid(message_id)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _event_attachments(item: dict[str, Any]) -> list[str]:
    out = []
    for meta in item.get("attachments") or []:
        if isinstance(meta, dict):
            name = str(meta.get("filename") or "(unnamed attachment)")
            ctype = str(meta.get("content_type") or "")
            size = meta.get("size")
            detail = " · ".join(
                x for x in (name, ctype, f"{size} B" if isinstance(size, int) else "") if x
            )
            out.append(detail)
        else:
            out.append(str(meta))
    return out


def _create_event(conn, *, customer_id: str, contact_id: str | None,
                  item: dict[str, Any], folder: str, validity: str, uid: str) -> str:
    event_id = IdGen(conn, "events", "EVT").next()
    is_auto = item.get("kind") == "auto_reply"
    when = str(item.get("received_at_bj") or now_str())
    sender = _email(item.get("from_addr"))
    subject = str(item.get("subject") or "").strip() or None
    body = str(item.get("body_text") or "")
    message_id = str(item.get("message_id") or "").strip() or None
    attachments = _event_attachments(item)
    summary = (
        f"自动回复已自动入库 · {sender}" if is_auto
        else f"客户邮件已自动入库 · {sender}"
    )
    outcome = (
        "检测为自动回复；仅入库，不计有效回复，不执行自动回复或 AI 分析"
        if is_auto else
        "已自动入库；未执行 AI 分析或自动回复"
    )
    conn.execute(
        """INSERT INTO events
           (id,customer_id,contact_id,channel,direction,event_type,intent,
            occurred_at_bj,subject,body,summary,attachments,outcome,message_id,
            source,source_hash,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            event_id, customer_id, contact_id, "email", "in",
            "自动回复" if is_auto else "客户回复",
            "自动回复" if is_auto else None,
            when, subject, body, summary,
            json.dumps(attachments, ensure_ascii=False) if attachments else None,
            outcome, message_id, _SOURCE,
            _source_hash(folder, validity, uid, message_id or ""),
            now_str(),
        ),
    )
    S.index_events(conn, [event_id])
    return event_id


def _advance_customer(conn, customer_id: str, *, when: str, is_auto: bool) -> bool:
    if is_auto:
        return False
    row = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not row:
        return False
    c = dict(row)
    if c.get("merged_into") or c.get("excluded"):
        return False

    old_status = c.get("status") or ""
    new_status = old_status
    # A real human reply re-opens a temporarily paused customer for reply handling.
    # Hard stops such as excluded/merged are handled above and remain fail-closed.
    if old_status == "暂停":
        new_status = "已回复"
    else:
        try:
            if not old_status or STATUSES.index(old_status) < STATUSES.index("已回复"):
                new_status = "已回复"
        except ValueError:
            new_status = "已回复"

    # A real incoming inquiry is business progress, but is not evidence that
    # Lanjing has sent its first introduction. Keep that metric send-backed.
    first = c.get("first_touch_at") if LBC.PUBLIC_BRAND == "lanjing" else (c.get("first_touch_at") or when)
    last = max(x for x in (c.get("last_touch_at"), when) if x)
    conn.execute(
        """UPDATE customers
           SET status=?, first_touch_at=?, last_touch_at=?, updated_at=?
           WHERE id=?""",
        (new_status, first, last, now_str(), customer_id),
    )
    if new_status != old_status:
        SV.log_change(
            conn, "customers", customer_id, "status", old_status, new_status,
            reason="收到真实客户邮件（IMAP自动同步）", actor="system",
        )
    return new_status != old_status


def ingest_reply(conn, item: dict[str, Any], *, rematch_id: str | None = None) -> dict[str, Any]:
    folder = str(item.get("folder") or "INBOX").strip() or "INBOX"
    validity = str(item.get("imap_uidvalidity") or "").strip()
    uid = str(item.get("uid") or "").strip()
    if not uid:
        raise ValueError("inbound email requires IMAP uid")

    existing = conn.execute(
        """SELECT * FROM email_inbound
           WHERE imap_folder=? AND imap_uidvalidity=? AND imap_uid=?""",
        (folder, validity, uid),
    ).fetchone()
    if rematch_id and (not existing or existing['id'] != rematch_id):
        raise ValueError('rematch transport identity mismatch')
    if rematch_id and existing and (existing['kind'] != 'reply' or existing['ai_ignored_at']):
        raise ValueError('only genuine non-ignored replies may be rematched')
    if existing and (not rematch_id or existing['match_status'] != 'unmatched' or existing['event_id']):
        return {"duplicate": True, **dict(existing)}

    message_id = str(item.get("message_id") or "").strip()
    message_norm = _mid(message_id) or None
    if message_norm:
        existing = conn.execute(
            "SELECT * FROM email_inbound WHERE message_id_norm=?",
            (message_norm,),
        ).fetchone()
        if existing and existing['id'] != rematch_id:
            return {"duplicate": True, "duplicate_by": "message_id", **dict(existing)}

    match = _match(conn, item)
    match_status = match["status"]
    customer_id = match.get("customer_id")
    contact_id = match.get("contact_id")
    event_id = None
    status_advanced = False
    tasks_closed = []
    blocked_running_tasks = []
    reply_task_id = None
    reply_task_created = False
    reply_task_ack_only = False
    opportunity_id = None
    if match.get("task_id") and customer_id:
        task_row = conn.execute(
            "SELECT opportunity_id FROM tasks WHERE id=? AND customer_id=?",
            (match.get("task_id"), customer_id),
        ).fetchone()
        opportunity_id = task_row["opportunity_id"] if task_row else None
    context_invalidation = None
    when = str(item.get("received_at_bj") or now_str())
    if match_status == "applied" and customer_id:
        event_id = _create_event(
            conn, customer_id=customer_id, contact_id=contact_id,
            item=item, folder=folder, validity=validity, uid=uid,
        )
        is_auto = item.get("kind") == "auto_reply"
        status_advanced = _advance_customer(
            conn, customer_id, when=when, is_auto=is_auto,
        )
        if not is_auto and event_id:
            # Use the same reliable timestamp written to the event. Email MCP records
            # normally carry received_at_bj, but if a provider omits it _create_event()
            # falls back to `when`; passing the raw missing field here used to defer
            # no-reply cadence closure until a later reconciliation pass.
            reply_at_bj = when
            context_invalidation = RDG.invalidate_for_new_reply(
                conn, customer_id, new_event_id=event_id,
                new_reply_at_bj=reply_at_bj,
            )
            task_result = IRT.close_stale_no_reply_tasks(
                conn, customer_id, reply_event_id=event_id,
                reply_at_bj=reply_at_bj,
            )
            tasks_closed = task_result["closed"]
            blocked_running_tasks = task_result["blockedRunning"]
            review = IRT.ensure_reply_review_task(
                conn, customer_id, reply_event_id=event_id, channel='email',
                subject=item.get('subject'), body=item.get('body_text'),
                reply_at_bj=reply_at_bj,
                opportunity_id=opportunity_id,
            )
            reply_task_id = review.get('id')
            reply_task_created = bool(review.get('created'))
            reply_task_ack_only = bool(review.get('acknowledgementOnly'))

    inbound_id = _transport_id(folder, validity, uid)
    if rematch_id:
        conn.execute('''UPDATE email_inbound SET match_status=?,match_method=?,
                     customer_id=?,contact_id=?,event_id=?,updated_at=? WHERE id=?''',
                     (match_status, match.get('method'), customer_id, contact_id,
                      event_id, now_str(), rematch_id))
        return {'id': rematch_id, 'match_status': match_status,
                'customer_id': customer_id, 'event_id': event_id, 'rematched': True}
    conn.execute(
        """INSERT INTO email_inbound
           (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,
            in_reply_to,references_json,from_name,from_addr,to_json,cc_json,
             subject,body_text,body_html,body_truncated,attachments_json,received_at_bj,
            kind,match_status,match_method,customer_id,contact_id,outbox_id,
            outbound_event_id,task_id,event_id,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            inbound_id, folder, validity, uid, message_id or None, message_norm,
            item.get("in_reply_to"),
            json.dumps(item.get("references") or [], ensure_ascii=False),
            item.get("from_name"), _email(item.get("from_addr")) or None,
            json.dumps(item.get("to") or [], ensure_ascii=False),
            json.dumps(item.get("cc") or [], ensure_ascii=False),
            item.get("subject"), item.get("body_text"), item.get("body_html") or None,
            1 if item.get("body_truncated") else 0,
            json.dumps(item.get("attachments") or [], ensure_ascii=False),
            when, item.get("kind") or "reply", match_status, match.get("method"),
            customer_id, contact_id, match.get("outbox_id"),
            match.get("outbound_event_id"), match.get("task_id"), event_id,
            now_str(), now_str(),
        ),
    )
    return {
        "id": inbound_id, "duplicate": False, "match_status": match_status,
        "match_method": match.get("method"), "reason": match.get("reason"),
        "customer_id": customer_id, "contact_id": contact_id,
        "outbox_id": match.get("outbox_id"),
        "outbound_event_id": match.get("outbound_event_id"),
        "task_id": match.get("task_id"), "opportunity_id": opportunity_id, "event_id": event_id,
        "kind": item.get("kind") or "reply",
        "status_advanced": status_advanced,
        "tasks_closed": tasks_closed,
        "blocked_running_tasks": blocked_running_tasks,
        "reply_task_id": reply_task_id,
        "reply_task_created": reply_task_created,
        "reply_task_ack_only": reply_task_ack_only,
        "context_invalidation": context_invalidation,
    }
