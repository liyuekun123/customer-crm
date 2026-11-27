"""Reconcile externally authored Mailbird Sent copies into the CRM timeline.

Read-only IMAP acquisition is supplied by the existing 4192 Alex mailbox
bridge. This module has NO SMTP, scheduling, approval, or transport code.
The source message must reply to a real CRM-matched inbound from the same
customer and exact recipient. Sent-folder evidence is NOT a delivery receipt.
"""
from __future__ import annotations

import datetime as dt
import re

from db import IdGen, now_str
from importers import common as C
import services as SV
import search as SEARCH
import inbound_reply_task_service as REPLY_TASKS

SOURCE = "Email MCP IMAP Sent (Mailbird external-client reconciliation)"
ACTOR = "external_sent_timeline_sync"


def _mid(value):
    return str(value or "").strip().strip("<>").casefold()


def _stamp(value):
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", text):
        raise ValueError("sent copy has no exact Beijing timestamp")
    dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    return text


def _validate(conn, record, *, customer_id, mailbox, recipient, mail_type):
    """Accept only one exact, attributable self-sent message, never a guess."""
    mid = _mid(record.get("message_id"))
    if not mid.startswith("mailbird-") or not mid.endswith("@lanjingchemical.com"):
        raise ValueError("message is not a proven Mailbird sent copy")
    if (record.get("folder") != "INBOX.Sent"
            or record.get("kind") != "mailbox_only"
            or record.get("reason") != "self_message"
            or str(record.get("from_addr") or "").strip().casefold() != mailbox
            or {str(x).strip().casefold() for x in (record.get("to") or [])} != {recipient}
            or record.get("body_truncated")):
        raise ValueError("sent copy's folder, sender, recipient or body is not authoritative")
    if not str(record.get("uid") or "").isdigit():
        raise ValueError("sent copy has no IMAP UID")
    stamp = _stamp(record.get("received_at_bj"))
    body = str(record.get("body_text") or "").strip()
    subject = str(record.get("subject") or "").strip()
    if not body or not subject:
        raise ValueError("sent copy has missing subject or body")
    contacts = conn.execute(
        """SELECT id FROM contacts WHERE customer_id=? AND lower(trim(email))=?
           ORDER BY is_primary DESC,id""", (customer_id,recipient),
    ).fetchall()
    if not contacts:
        raise ValueError("recipient is not a known contact of this customer")
    parent = conn.execute(
        """SELECT id,received_at_bj FROM email_inbound
           WHERE customer_id=? AND lower(trim(from_addr))=?
             AND lower(trim(message_id))=?
             AND match_status='applied'""",
        (customer_id,recipient,str(record.get("in_reply_to") or "").strip().casefold()),
    ).fetchall()
    if len(parent) != 1 or not parent[0]["received_at_bj"] or stamp <= parent[0]["received_at_bj"]:
        raise ValueError("Mailbird reply does not match a unique earlier CRM customer inbound")
    if mail_type == "报价":
        if not (re.search(r"\bFOB\b",body,re.I)
                and re.search(r"AO[-\s]*B215[^\n]*USD\s*2[.]90\s*/\s*kg",body,re.I)
                and re.search(r"AO[-\s]*168[^\n]*USD\s*3[.]05\s*/\s*kg",body,re.I)):
            raise ValueError("mailbox quotation content differs from the evidenced offer")
    elif mail_type == "资料补发":
        filenames={str(x.get("filename") or "") for x in (record.get("attachments") or [])}
        if not {"AO-168_COA_LANJING.pdf","AO-B215_COA_LANJING.pdf"}.issubset(filenames):
            raise ValueError("expected reattached COAs were not found in Sent copy")
    else:
        raise ValueError("unsupported one-time Mailbird reconciliation category")
    duplicate=conn.execute(
        """SELECT id,customer_id FROM events
           WHERE lower(trim(message_id,'<>'))=? LIMIT 2""",(mid,),
    ).fetchall()
    if any(x["customer_id"]!=customer_id for x in duplicate):
        raise ValueError("Message-ID already belongs to another customer")
    outbox=conn.execute(
        """SELECT id FROM email_outbox
           WHERE lower(trim(smtp_message_id,'<>'))=? LIMIT 1""",(mid,),
    ).fetchone()
    if outbox:
        raise ValueError("Message-ID already recorded through CRM's SMTP transport")
    return {"message_id":str(record["message_id"]), "timestamp":stamp,
            "parent_id":parent[0]["id"], "contact_id":contacts[0]["id"],
            "duplicate_event_id":duplicate[0]["id"] if duplicate else None,
            "subject":subject, "body":body}


def reconcile(conn, *, customer_id, mailbox, recipient, records,
              sent_uidvalidity, expected_uids, stale_quote_draft=None,
              dry_run=True):
    """Idempotent, audited one-thread reconciliation.

    Caller must hold a transaction when dry_run=False, and commit only after
    checking the entire result. Ingestion never treats a CRM draft as sent.
    """
    mailbox=str(mailbox).strip().casefold()
    recipient=str(recipient).strip().casefold()
    if mailbox!="alex@lanjingchemical.com" or not recipient:
        raise ValueError("wrong sender identity")
    if not str(sent_uidvalidity or "").isdigit():
        raise ValueError("missing IMAP UIDVALIDITY")
    if not records or set(str(x.get("uid")) for x in records) != set(expected_uids):
        raise ValueError("Sent UID set was not exactly the approved reconciliation set")
    customer=conn.execute("SELECT id,last_touch_at FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not customer:
        raise ValueError("customer not found")
    validated=[]
    for record in records:
        mail_type="报价" if str(record.get("uid")) == "252" else "资料补发"
        facts=_validate(conn,record,customer_id=customer_id,
                        mailbox=mailbox,recipient=recipient,mail_type=mail_type)
        validated.append((record,mail_type,facts))
    validated.sort(key=lambda item:item[2]["timestamp"])
    result={"dry_run":bool(dry_run),"imported":[],"already_present":[],
            "completed_reply_tasks":[],"cancelled_unapproved_draft":None}
    latest_stamp=None
    latest_eid=None
    for record,mail_type,facts in validated:
        existing=facts["duplicate_event_id"]
        if existing:
            result["already_present"].append(existing)
            eid=existing
        else:
            if dry_run:
                eid="preview:"+str(record["uid"])
            else:
                eid=C.add_event(
                    conn,IdGen(conn,"events","EVT"),customer_id,
                    channel="email",direction="out",event_type=mail_type,
                    occurred_at_bj=facts["timestamp"],subject=facts["subject"],
                    body=facts["body"],contact_id=facts["contact_id"],
                    message_id=facts["message_id"],
                    attachments=record.get("attachments") or [],
                    related_products=["AO-B215","AO-168"],
                    outcome="Mailbird 邮箱已发送文件夹可核查；不代表 SMTP 送达确认",
                    source=SOURCE,
                    summary=(f"Mailbird 外部邮件同步 · {mail_type} · "
                             f"INBOX.Sent UID {record['uid']}"),
                )
                if not eid:
                    raise RuntimeError("event source-hash duplicate during reconciliation")
                SEARCH.index_events(conn,[eid])
                SV.log_change(
                    conn,"events",eid,"source",None,SOURCE,
                    actor=ACTOR,reason="使用 IMAP Sent 真实 Message-ID/UID 和原客户回复核对后补录；没有 SMTP 发送",
                    evidence={"imap_folder":"INBOX.Sent","imap_uid":str(record["uid"]),
                              "uidvalidity":str(sent_uidvalidity),
                              "parent_inbound_id":facts["parent_id"],
                              "message_id":facts["message_id"]},
                )
            result["imported"].append({"event_id":eid,"mail_type":mail_type,
                                       "sent_at_bj":facts["timestamp"],"uid":str(record["uid"])})
        if latest_stamp is None or facts["timestamp"]>latest_stamp:
            latest_stamp=facts["timestamp"]
            latest_eid=eid

    if dry_run:
        return result
    if latest_stamp:
        old=customer["last_touch_at"]
        if not old or latest_stamp > old:
            conn.execute(
                "UPDATE customers SET last_touch_at=?,updated_at=? WHERE id=?",
                (latest_stamp,now_str(),customer_id),
            )
            SV.log_change(conn,"customers",customer_id,"last_touch_at",old,latest_stamp,
                          actor=ACTOR,reason="Mailbird Sent Message-ID 证据核实的最近外发时间")
        task_changes=REPLY_TASKS.close_reply_review_tasks_after_outbound(
            conn,customer_id,outbound_event_id=latest_eid,outbound_at_bj=latest_stamp,
            actor=ACTOR,
        )
        result["completed_reply_tasks"]=task_changes.get("closed") or []
    if stale_quote_draft:
        row=conn.execute(
            "SELECT * FROM email_outbox WHERE id=? AND customer_id=?",
            (stale_quote_draft,customer_id),
        ).fetchone()
        if row:
            draft=dict(row)
            if draft["status"] == "cancelled" and draft["approval_status"] == "revoked":
                result["cancelled_unapproved_draft"]=stale_quote_draft
            elif (draft["status"] in ("draft","awaiting_approval")
                  and draft["approval_status"] in ("pending","awaiting_approval")
                  and not any(draft.get(x) for x in ("approved_at","scheduled_at","sent_at",
                         "smtp_message_id","email_mcp_msgid","claimed_by"))
                  and any(
                      mail_type=="报价" and facts["parent_id"]==draft["reply_to_inbound_id"]
                      for _,mail_type,facts in validated
                  )):
                cur=conn.execute(
                    """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
                       needs_attention=0,updated_at=?,
                       error='已通过 Mailbird 外部发信；此 CRM 草稿未发送，避免重复报价'
                       WHERE id=? AND status IN ('draft','awaiting_approval')
                         AND approved_at IS NULL AND scheduled_at IS NULL
                         AND sent_at IS NULL AND smtp_message_id IS NULL
                         AND email_mcp_msgid IS NULL""",(now_str(),stale_quote_draft),
                )
                if cur.rowcount!=1:
                    raise RuntimeError("pending CRM draft changed during external reconciliation")
                SV.log_change(conn,"email_outbox",stale_quote_draft,
                              "status",draft["status"],"cancelled",actor=ACTOR,
                              reason="经 IMAP Sent 验证外部 Mailbird 报价；仅撤回未审批 CRM 草稿，非 CRM 发件",
                              evidence={"external_sent_message_id":next(
                                  facts["message_id"] for _,kind,facts in validated if kind=="报价")})
                result["cancelled_unapproved_draft"]=stale_quote_draft
            else:
                raise ValueError("CRM draft has a human/dispatch commitment; refusing to change")
    return result
