"""Read-only communication evidence adapters for the existing Lanjing schema.

No new source of truth and no network/provider calls. Customer+contact joins are
always customer scoped. Transport evidence is not inferred from manual notes.
"""
from __future__ import annotations
from typing import Any
import re

import first_touch_evidence_brief as FIRST
import luoke_business_context as BUSINESS


def product_mentions(text: str, seller_codes=()) -> list[str]:
    """Validated numeric grammar plus exact catalog tokens (UV-P, APP, BDP).

    Avoid short English acronyms and pure numeric grades as ungrounded
    detections; short alphabetical codes require exact upper-case spelling.
    This is only a mention extractor, never proof of buyer demand.
    """
    value=str(text or "")
    codes=[]
    for code in BUSINESS.product_mentions(value):
        # The broad legacy parser treats lowercase "app" as chemical APP;
        # short alphabetic grade tokens require uppercase exact spelling.
        if code.isalpha() and len(code)<=5 and not re.search(
             r"(?<![A-Za-z0-9-])"+re.escape(code)+r"(?![A-Za-z0-9-])",
             value):
            continue
        codes.append(code)
    seen=set(codes)
    for raw in sorted(seller_codes or (),key=lambda x:(-len(str(x)),str(x))):
        code=str(raw or "").strip().upper()
        if not code or code in seen or code.isdigit():
            continue
        if not any(ch.isalpha() for ch in code):
            continue
        pattern=r"(?<![A-Za-z0-9-])"+re.escape(code)+r"(?![A-Za-z0-9-])"
        flags=0 if code.isalpha() and len(code)<=5 else re.I
        if re.search(pattern,value,flags):
            codes.append(code)
            seen.add(code)
    return codes


def _historical_codes(rows, seller_codes=()):
    """Mentioned in real SMTP/accepted inbound, not verified buyer usage."""
    codes=[]
    for row in rows:
        for field in ("subject","body_text"):
            for code in product_mentions(str(row.get(field) or ""),seller_codes):
                if code not in codes:
                    codes.append(code)
    return codes[:24]


def one(conn, sql: str, params=()) -> dict[str, Any] | None:
    row=conn.execute(sql,params).fetchone()
    return dict(row) if row is not None else None


def many(conn, sql: str, params=()) -> list[dict[str,Any]]:
    return [dict(r) for r in conn.execute(sql,params).fetchall()]


def customer(conn, cid: str) -> dict | None:
    return one(conn, """SELECT id,name,domain,country,region,tz,customer_type,status,
        excluded,merged_into,stop_reason,stop_note,owner_user_id,profile_md,
        created_at,updated_at FROM customers WHERE id=?""",(cid,))


def contact(conn, cid: str, contact_id: str | None) -> dict | None:
    if not contact_id:return None
    found=one(conn, """SELECT id,customer_id,name,role,role_class,email,
        phone,whatsapp,source,email_status,verify_result,verified_at,email_mx,
        is_do_not_send FROM contacts WHERE id=? AND customer_id=?""",
        (contact_id,cid))
    if found is None:
        raise ValueError("contact_not_in_customer")
    return found


def official_brief(conn, cid: str, domain: str | None) -> dict:
    return FIRST.from_research(conn,cid,domain or "")

def official_research_observed_at(conn, cid: str) -> str | None:
    source=one(conn, """SELECT updated_at FROM crm_intake_research_jobs
        WHERE customer_id=? AND status='done'
        ORDER BY updated_at DESC,id DESC LIMIT 1""",(cid,))
    return source.get("updated_at") if source else None



def catalog_codes(conn) -> set[str]:
    return {str(r["code"]).upper() for r in many(conn,
            "SELECT code FROM products WHERE COALESCE(code,'')<>''")}

def sellable_catalog_codes(conn) -> set[str]:
    """Authorized seller grades (including documented owner exceptions)."""
    return {str(row.get("code") or "").strip().upper()
            for row in BUSINESS.allowed_products(conn)
            if str(row.get("code") or "").strip()}



def reliable_timeline(conn,cid: str, as_of: str, seller_codes=()) -> dict:
    """Only confirmed transport rows are send/reply facts.

    Raw manual notes are reported separately; unverified sends do not consume
    cadence, trigger answered state or become a delivery receipt.
    """
    sent=many(conn, """SELECT id,contact_id,to_addr,subject,body_text,sent_at,
        smtp_message_id,in_reply_to,references_json,task_id
        FROM email_outbox WHERE customer_id=?
          AND status IN ('sent','sent_archive_failed')
          AND TRIM(COALESCE(smtp_message_id,''))<>'' AND sent_at IS NOT NULL
          AND sent_at<=? ORDER BY sent_at DESC,id DESC LIMIT 30""",(cid,as_of))
    email_replies=many(conn, """SELECT id,event_id,contact_id,outbox_id,
        received_at_bj,subject,body_text,message_id
        FROM email_inbound WHERE customer_id=? AND kind='reply'
          AND match_status='applied' AND received_at_bj<=?
        ORDER BY received_at_bj DESC,id DESC LIMIT 30""",(cid,as_of))
    whatsapp_replies=many(conn, """SELECT id,event_id,contact_id,timestamp_text,
        message_key FROM whatsapp_inbound WHERE customer_id=?
        AND match_status='imported' AND direction='in'
        ORDER BY created_at DESC,id DESC LIMIT 30""",(cid,))
    manual_count=one(conn, """SELECT COUNT(*) AS n FROM events
        WHERE customer_id=? AND source LIKE 'signed_manual_%'""",(cid,))
    active_mail=many(conn, """SELECT id,status,contact_id,task_id,send_at_beijing
        FROM email_outbox WHERE customer_id=?
         AND status IN ('draft','awaiting_approval','scheduled','sending')
        ORDER BY created_at DESC LIMIT 20""",(cid,))
    active_wa=many(conn, """SELECT id,status,contact_id,task_id
        FROM whatsapp_outbox WHERE customer_id=?
         AND status IN ('draft','awaiting_approval','scheduled','sending')
        ORDER BY created_at DESC LIMIT 20""",(cid,))
    reply_times=[e["received_at_bj"] for e in email_replies if e.get("received_at_bj")]
    # WhatsApp raw timestamp_text is heterogeneous; report id and provenance,
    # do not use it to compare with Beijing datetime without normalization.
    return {
        "last_real_send_id":sent[0]["id"] if sent else None,
        "last_real_send_at_bj":sent[0]["sent_at"] if sent else None,
        "first_real_send_at_bj":sent[-1]["sent_at"] if sent else None,
        "active_mail_drafts":[dict(r) for r in active_mail],
        "active_whatsapp_drafts":[dict(r) for r in active_wa],
        "last_real_send_message_id":sent[0]["smtp_message_id"] if sent else None,
        "last_verified_reply_id":email_replies[0]["event_id"] or email_replies[0]["id"]
            if email_replies else (whatsapp_replies[0]["event_id"] or whatsapp_replies[0]["id"]
            if whatsapp_replies else None),
        "last_verified_email_reply_at_bj":max(reply_times) if reply_times else None,
        # Trust only applied, matched inbound, not manual event commentary.
        # The excerpt remains internal context for deterministic reply QA;
        # it is never exposed in the public/aggregated shadow report.
        "last_verified_email_reply_excerpt":(
            str(email_replies[0].get("body_text") or "")[:1000]
            if email_replies else None),
        "sent_email_count":len(sent),
        "verified_email_reply_count":len(email_replies),
        "verified_whatsapp_reply_count":len(whatsapp_replies),
        "manual_note_count":int((manual_count or {}).get("n") or 0),
        "historical_sent_codes":_historical_codes(sent,seller_codes),
        "historical_inbound_codes":_historical_codes(email_replies,seller_codes),
        "sent_email_refs":[{"outbox_id":x["id"],"sent_at_bj":x["sent_at"],
            "message_id":x["smtp_message_id"],"contact_id":x["contact_id"],
            "recipient":x["to_addr"],"in_reply_to":x["in_reply_to"]}
            for x in sent[:8]],
        "verified_reply_refs":[{"id":x["id"],"event_id":x["event_id"],
            "received_at_bj":x["received_at_bj"],"contact_id":x["contact_id"]}
            for x in email_replies[:8]],
        "verified_wa_reply_refs":[{"id":x["id"],"event_id":x["event_id"],
            "contact_id":x["contact_id"]} for x in whatsapp_replies[:8]],
    }


def commercial_context(conn,cid: str) -> dict:
    opportunities=many(conn, """SELECT id,stage,application,product_codes_json,
        demand_summary,created_at,updated_at FROM sales_opportunities
        WHERE customer_id=? ORDER BY updated_at DESC,id DESC LIMIT 8""",(cid,))
    quotes=many(conn, """SELECT id,event_id,opportunity_id,product_code,
        currency,valid_until,created_at FROM quotes
        WHERE customer_id=? ORDER BY created_at DESC,id DESC LIMIT 12""",(cid,))
    samples=many(conn, """SELECT id,opportunity_id,status,product_code,
        shipped_at,delivered_at,created_at FROM opportunity_samples
        WHERE customer_id=? ORDER BY created_at DESC,id DESC LIMIT 12""",(cid,))
    return {
        "opportunities":[{"id":x["id"],"stage":x["stage"],
           "application":x["application"],"product_codes_json":x["product_codes_json"],
           "demand_summary":x["demand_summary"]} for x in opportunities],
        # Quotes are historical CRM entries, not implicitly approved/current.
        "recorded_quote_ids":[x["id"] for x in quotes],
        "confirmed_quote_ids":[],
        "quotes_verified_for_customer_copy":False,
        "samples":[{"id":x["id"],"status":x["status"],
                    "product_code":x["product_code"],
                    "shipped_at":x["shipped_at"],"delivered_at":x["delivered_at"]}
                    for x in samples],
        "terms_verified":False,
    }


def cadence_tasks(conn,cid: str) -> list[dict]:
    return many(conn, """SELECT id,task_type,status,due_date,kind,is_send,
        source_task_id,sent_event_id,opportunity_id,note
        FROM tasks WHERE customer_id=? AND status='open'
          AND task_type IN ('no_reply_followup','lanjing_development_followup',
            'lanjing_existing_contact_replacement','low_frequency_review',
            'opportunity_follow_quote_sample',
            'opportunity_explicit_action','reply_review')
        ORDER BY due_date,id LIMIT 30""",(cid,))


def restrictions(customer: dict, contact:dict | None) -> list[dict]:
    out=[]
    def add(code,reason,scope="hard"):
        out.append({"code":code,"reason":reason,"scope":scope})
    if customer.get("excluded"):
        add("customer_excluded","customer_excluded")
    if customer.get("merged_into"):
        add("customer_merged","customer_merged")
    if str(customer.get("status") or "").strip() in {"暂停","不再开发","无效联系人"}:
        add("customer_stopped","customer_status="+str(customer.get("status")))
    if str(customer.get("stop_reason") or "").strip():
        add("historical_stop_reason_needs_review","customer_stop_reason","review")
    if contact:
        if contact.get("is_do_not_send"):
            add("contact_do_not_send","contact_suppression")
        # Insufficient contact verification is NOT a hard customer stop;
        # it blocks *use of this recipient* in routing.
        if contact.get("email") and not (contact.get("email_mx") and
            str(contact.get("verify_result") or "")=="通过"):
            add("email_not_accepted","recipient_not_accepted","recipient")
    return out
