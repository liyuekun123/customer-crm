"""Account-bound independent Sent evidence for personal CRM results.

Queries the original account's IMAP history; never uses global Alex credentials.
"""
import json
import os
import multi_sales_sent_mime_digest as MIME
import multi_sales_attachment_receipt_m643 as ATTACH
import multi_sales_imap_attestation_m710 as ATTEST
import multi_sales_sent_attestation as SENT_ATTEST
from email.utils import getaddresses
import multi_sales_email_dispatch as DISPATCH
import multi_sales_mailbox as MAIL
import multi_sales_step4_transport as UNIFIED
import multi_sales_step4_sent_client as UNIFIED_SENT

def _addresses(value):
    if isinstance(value,(list,tuple)): items=value
    else: items=[value or ""]
    return {addr.strip().lower() for _,addr in getaddresses([str(v) for v in items]) if addr.strip()}


def _normalize_subject(value):
    """Normalize RFC 2047/5322 header-folding whitespace (e.g. '  —' vs ' —')."""
    return " ".join(str(value or "").split())

def verify(conn,row,job):
    try:
        account=row["mailbox_account_id"]
        mailbox=MAIL.bound_mailbox(conn,row["sales_owner_user_id"],account,for_reconcile=True)
        sender=str(mailbox["address_normalized"]).lower()
        message_id=str(job.get("smtp_message_id") or "")
        if not message_id or "\r" in message_id or "\n" in message_id or '"' in message_id:
            return None
        nonce=ATTEST.nonce()
        criterion='HEADER Message-ID "'+message_id+'"'
        if UNIFIED.selected(conn,row['sales_owner_user_id'],row['id']):
            result=UNIFIED_SENT.fetch(conn,row,nonce,criterion)
            pin_path=(os.environ.get('LANJING_IMAP_TRUSTED_KEYS_FILE') or
                      os.environ.get('CRM_IMAP_ATTESTATION_PIN_FILE') or
                      str(__import__('pathlib').Path(__file__).resolve().parents[1]/
                          'runtime/imap_attestation_public_keys.json'))
        else:
            result=DISPATCH.history_search(conn,row,folder="Sent",
                criterion=criterion,limit=3,receipt_nonce=nonce)
            pin_path=os.environ.get("CRM_IMAP_ATTESTATION_PIN_FILE")
        pin=ATTEST.load_pin(pin_path,account)
        if not pin or not ATTEST.signing_required(pin_path,account):
            return None
        result=SENT_ATTEST.verify(result,public_b64=pin,account_id=account,
            mailbox_id=sender,nonce=nonce,criterion=criterion)
        if (not isinstance(result,dict) or result.get("ok") is not True
            or result.get("status")!="history_search" or result.get("truncated")
            or result.get("total_matches")!=1
            or result.get("returned")!=1
            or result.get("criterion")!=criterion):
            return None
        items=result.get("items")
        if not isinstance(items,list) or len(items)!=1:return None
        item=items[0]
        uid=str(item.get("uid") or "")
        if (item.get("folder")!="Sent" or item.get("message_id")!=message_id
            or not uid.isdigit() or int(uid)<1):return None
        if _addresses(item.get("from"))!={sender}:return None
        if _addresses(item.get("to"))!=_addresses(row.get("to_addr")):return None
        if _addresses(item.get("cc"))!=_addresses(row.get("cc")):return None
        if _normalize_subject(item.get("subject"))!=_normalize_subject(row.get("subject")):return None
        if str(item.get("in_reply_to") or "")!=str(row.get("in_reply_to") or ""):return None
        refs=json.loads(row.get("references_json") or "[]")
        if not isinstance(refs,list):return None
        actual=str(item.get("references") or "")
        # Compare complete RFC Message-ID tokens, not substring presence:
        # <id-1@example> must not match <id-11@example>.
        expected_refs=[str(ref).strip() for ref in refs]
        actual_refs=actual.split()
        if any(not ref or "\\r" in ref or "\\n" in ref for ref in expected_refs):return None
        if expected_refs!=actual_refs:return None
        if not isinstance(item.get("mime_evidence"),dict):return None
        paths=json.loads(row.get("attachments_json") or "[]")
        if not isinstance(paths,list):return None
        manifest=[]
        if paths:
            ATTACH.verify_at_dispatch(conn,row)
            receipt=conn.execute(
                "SELECT manifest_json FROM personal_email_attachment_receipts WHERE email_id=?",
                (row["id"],)).fetchone()
            if not receipt:return None
            manifest=json.loads(receipt["manifest_json"])
            if len(manifest)!=len(paths):return None
        if not MIME.approved_evidence_matches(item["mime_evidence"],row,manifest):return None
        return {"matches":1,"folder":"Sent","uid":uid,
                "message_id":message_id,"mailbox_account_id":account}
    except Exception:
        return None
