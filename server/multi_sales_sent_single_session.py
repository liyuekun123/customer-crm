"""Single-session, read-only Sent search and bounded MIME evidence."""
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
import multi_sales_sent_mime_digest as MIME
import multi_sales_sent_attestation as SENT

def collect(service,criterion):
    if not SENT.MESSAGE_ID_CRITERION.fullmatch(criterion or ""):
        raise ValueError("Invalid Sent Message-ID criterion")
    with service.imap_scan_session() as imap:
        ceiling=getattr(imap,"max_read_bytes",None)
        imap.max_read_bytes=min(ceiling,MIME.MAX_MIME_BYTES) if ceiling is not None else MIME.MAX_MIME_BYTES
        uids=imap.search("Sent",criterion)
        if len(uids)!=1 or not str(uids[0]).isdigit() or int(uids[0])<1:
            raise ValueError("Sent match not unique")
        uid=str(uids[0])
        raw=imap.read("Sent",uid)
        msg=BytesParser(policy=policy.default).parsebytes(raw)
        if msg.defects:raise ValueError("Malformed Sent MIME")
        def addresses(name):
            return [address.strip().lower() for _,address in
                    getaddresses(msg.get_all(name,[]) or []) if address.strip()]
        item={"uid":uid,"folder":"Sent","from":addresses("From"),"to":addresses("To"),
              "cc":addresses("Cc"),"subject":str(msg.get("Subject") or "").strip() or None,
              "message_id":str(msg.get("Message-ID") or "").strip() or None,
              "in_reply_to":str(msg.get("In-Reply-To") or "").strip() or None,
              "references":str(msg.get("References") or "").strip() or None,
              "mime_evidence":MIME.evidence(raw)}
        expected=criterion.split('"',2)[1]
        if item["message_id"]!=expected:
            raise ValueError("Sent Message-ID differs from search")
        return {"ok":True,"status":"history_search","folder":"Sent",
                "criterion":criterion,"total_matches":1,"returned":1,
                "truncated":False,"items":[item]}
