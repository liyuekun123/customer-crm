"""Read-only first natural IMAP-arrival reconciliation; no mailbox or SMTP I/O.

Historical signature indicators are not a cryptographic replay of IMAP
bodies. Reports only UID/category counts, never customer details.
"""
from __future__ import annotations

import collections
import json

import multi_sales_imap_attestation_m710 as SIGN

STREAMS=("replies","bounces")
LIMIT=10000


def _review_signed(raw,key_id):
    try:
        evidence=json.loads(raw or "{}")
    except (TypeError,ValueError):
        return False
    proof=evidence.get("_imap_receipt_proof")
    return bool(isinstance(proof,dict)
        and proof.get("verified") is True
        and proof.get("version")==SIGN.VERSION
        and proof.get("key_id")==key_id
        and isinstance(proof.get("scan_sha256"),str)
        and len(proof["scan_sha256"])==64)


def audit(conn,*,accounts:dict,baselines:dict,key_file,max_samples:int=25):
    """An immutable starting UID exposes first arrivals even after later polls.

    An event-less receipt may represent a deliberately ignored cross-stream
    message, an internal notice, or a duplicate; it is *not* automatically
    an ingestion failure. New reviews and business rows without UID receipts
    are integrity problems because they should share one transaction.
    """
    if not 1<=max_samples<=100:
        raise ValueError("max_samples out of range")
    result={}
    findings=[]
    new=False
    for label,account in accounts.items():
        try:
            key=SIGN.load_pin(str(key_file),account)
            required=SIGN.signing_required(str(key_file),account)
        except (OSError,ValueError,TypeError):
            key=None
            required=False
        if not key or not required:
            findings.append(f"{label}_mandatory_pin_missing")
        key_id=SIGN.key_id(key) if key else None
        streams={}
        for stream in STREAMS:
            try:
                state=baselines[account][stream]
                generation=str(state["uidvalidity"])
                baseline=int(state["last_uid"])
            except (KeyError,TypeError,ValueError) as exc:
                raise ValueError("Missing verified pre-arrival UID baseline") from exc
            if not generation or baseline<0:
                raise ValueError("Bad original UID checkpoint")
            cursor=conn.execute(
                """SELECT uidvalidity,last_uid FROM email_account_sync_cursors
                   WHERE account_id=? AND stream=? AND folder='INBOX'""",
                (account,stream)).fetchone()
            current=int(cursor[1]) if cursor else None
            if (not cursor or str(cursor[0])!=generation or current<baseline):
                findings.append(f"{label}_{stream}_cursor_baseline_conflict")
            receipts=conn.execute(
                """SELECT uid,event_id FROM email_account_message_receipts
                   WHERE account_id=? AND stream=? AND folder='INBOX'
                     AND uidvalidity=? AND uid>?
                   ORDER BY uid LIMIT ?""",
                (account,stream,generation,baseline,LIMIT+1)).fetchall()
            truncated=len(receipts)>LIMIT
            if truncated:
                findings.append(f"{label}_{stream}_audit_receipt_limit")
                receipts=receipts[:LIMIT]
            counts=collections.Counter()
            examples=[]
            for uid,event in receipts:
                uid=int(uid)
                review=conn.execute(
                    """SELECT reason,evidence_json,status,linked_customer_id
                       FROM email_account_inbound_review
                       WHERE account_id=? AND stream=? AND folder='INBOX'
                         AND uidvalidity=? AND uid=?""",
                    (account,stream,generation,uid)).fetchone()
                if event and review:
                    matched=conn.execute(
                        """SELECT 1 FROM email_inbound
                           WHERE event_id=? AND customer_id=? AND mailbox_account_id=?
                             AND imap_folder=? AND imap_uidvalidity=?
                             AND imap_uid=?""",
                        (event,review[3],account,f"acct:{account}:INBOX",
                         generation,str(uid)),
                    ).fetchone() if stream=="replies" else None
                    if (review[2]!="recovered" or not matched
                            or not _review_signed(review[1],key_id)):
                        findings.append(f"{label}_{stream}_event_review_conflict")
                if event:
                    attribution=conn.execute(
                        """SELECT channel_account_id,attribution_method
                           FROM activity_attribution WHERE event_id=?""",
                        (event,)).fetchone()
                    if (attribution and attribution[0]==account
                        and attribution[1]=="signed_imap_account_inbound"):
                        classification="signed_attributed_event"
                    else:
                        classification="event_attribution_conflict"
                        findings.append(f"{label}_{stream}_event_attribution_conflict")
                    if conn.execute(
                        """SELECT 1 FROM email_account_message_receipts
                           WHERE event_id=? AND account_id<>? LIMIT 1""",
                        (event,account)).fetchone():
                        findings.append(f"{label}_{stream}_cross_account_event_id")
                elif review:
                    if _review_signed(review[1],key_id):
                        classification="signed_owner_review"
                    else:
                        classification="review_missing_signed_proof"
                        findings.append(f"{label}_{stream}_review_missing_signed_proof")
                else:
                    classification="ignored_or_duplicate_unproven"
                counts[classification]+=1
                if current is not None and uid>current:
                    findings.append(f"{label}_{stream}_receipt_ahead_of_cursor")
                if len(examples)<max_samples:
                    info={"uid":uid,"classification":classification}
                    if review:info["review_reason"]=str(review[0] or "")[:90]
                    examples.append(info)
            orphan_reviews=conn.execute(
                """SELECT COUNT(*) FROM email_account_inbound_review r
                   WHERE r.account_id=? AND r.stream=? AND r.folder='INBOX'
                     AND r.uidvalidity=? AND r.uid>?
                     AND NOT EXISTS (
                       SELECT 1 FROM email_account_message_receipts m
                       WHERE m.account_id=r.account_id AND m.stream=r.stream
                         AND m.folder=r.folder AND m.uidvalidity=r.uidvalidity
                         AND m.uid=r.uid)""",
                (account,stream,generation,baseline)).fetchone()[0]
            if orphan_reviews:
                findings.append(f"{label}_{stream}_review_missing_uid_receipt")
            table="email_inbound" if stream=="replies" else "email_bounces"
            orphan_business=conn.execute(
                f"""SELECT COUNT(*) FROM {table} e
                    WHERE e.mailbox_account_id=?
                      AND e.imap_folder=? AND e.imap_uidvalidity=?
                      AND CAST(e.imap_uid AS INTEGER)>?
                      AND NOT EXISTS(
                        SELECT 1 FROM email_account_message_receipts m
                        WHERE m.account_id=? AND m.stream=? AND m.folder='INBOX'
                          AND m.uidvalidity=?
                          AND m.uid=CAST(e.imap_uid AS INTEGER))""",
                (account,f"acct:{account}:INBOX",generation,baseline,
                 account,stream,generation)).fetchone()[0]
            if orphan_business:
                findings.append(f"{label}_{stream}_business_missing_uid_receipt")
            # One DSN UID can apply multiple independent bounced recipients.
            # The single receipt event_id alone is insufficient to prove
            # attribution for every related business event; inspect each.
            wrong_business_attribution=0
            for (event_id,attr_account,attr_method) in conn.execute(
                f"""SELECT e.event_id,a.channel_account_id,
                           a.attribution_method
                    FROM {table} e LEFT JOIN activity_attribution a
                      ON a.event_id=e.event_id
                    WHERE e.mailbox_account_id=? AND e.imap_folder=?
                      AND e.imap_uidvalidity=?
                      AND CAST(e.imap_uid AS INTEGER)>?
                      AND e.event_id IS NOT NULL""",
                (account,f"acct:{account}:INBOX",generation,baseline),
            ):
                if (attr_account!=account
                        or attr_method!="signed_imap_account_inbound"):
                    wrong_business_attribution+=1
            if wrong_business_attribution:
                findings.append(f"{label}_{stream}_business_event_attribution_conflict")
            streams[stream]={
                "baseline_uid":baseline,"cursor_uid":current,
                "generation_matches":bool(cursor and str(cursor[0])==generation),
                "new_receipts":len(receipts),"receipt_limit_hit":truncated,
                "categories":dict(sorted(counts.items())),
                "review_without_receipt":orphan_reviews,
                "business_without_receipt":orphan_business,
                "business_event_attribution_conflicts":wrong_business_attribution,
                "uid_only_samples":examples,
            }
            new|=bool(receipts)
        result[label]={"account_id":account,"streams":streams}
    return {
        "read_only":True,"writes_performed":False,
        "healthy":not findings,"first_arrival_observed":new,
        "acceptance_status":(
            "integrity_findings" if findings else
            "new_uid_receipts_reconciled" if new
            else "awaiting_natural_arrival"),
        "accounts":result,"findings":sorted(set(findings)),
        "limits":{"receipts_per_stream":LIMIT,"uid_examples":max_samples},
        "proof_scope":"Persisted sender-account provenance, not cryptographic replay",
    }
