"""Bounded, no-body-return MIME semantic fingerprint for independent Sent evidence.

Never trust unbounded raw MIME; caller must read with BODY.PEEK[] and a byte cap.
"""
import hashlib
import json
import re
from email import policy
from email.parser import BytesParser

MAX_MIME_BYTES=16*1024*1024
MAX_PARTS=64
MAX_PART_BYTES=12*1024*1024

# Exact 1x1 open-tracking pixel stripped ONLY from our own IMAP Sent archive
# copy (see luoke-email-mcp/mailimap.py:strip_tracking_pixels_for_sent_archive)
# so viewing Sent never records false recipient opens.
_SENT_ARCHIVE_TRACKING_PIXEL_RE=re.compile(
    r"""<img\b[^>]{0,400}\bsrc\s*=\s*(["'])https?://(?:track\.lanjingchemical\.com|tracking\.example\.test)/o/[A-Za-z0-9_-]{30,100}\1[^>]*>""",
    re.I,
)

class MimeEvidenceError(ValueError):pass

def digest(raw:bytes):
    if not isinstance(raw,bytes) or not 0<len(raw)<=MAX_MIME_BYTES:
        raise MimeEvidenceError("Missing or oversized MIME")
    try:msg=BytesParser(policy=policy.default).parsebytes(raw)
    except Exception as exc:raise MimeEvidenceError("Invalid MIME") from exc
    if msg.defects:raise MimeEvidenceError("Malformed MIME")
    bodies={}
    attachments=[]
    parts=list(msg.walk())
    if len(parts)>MAX_PARTS:raise MimeEvidenceError("Too many MIME parts")
    for part in parts:
        if part.is_multipart():continue
        if part.defects:raise MimeEvidenceError("Malformed MIME part")
        typ=part.get_content_type()
        disp=part.get_content_disposition()
        filename=part.get_filename()
        data=part.get_payload(decode=True)
        if not isinstance(data,bytes) or len(data)>MAX_PART_BYTES:
            raise MimeEvidenceError("Missing or oversized MIME part")
        if disp=="attachment" or filename:
            if not filename or disp not in ("attachment","inline"):
                raise MimeEvidenceError("Ambiguous attachment")
            attachments.append({"name":filename,"size":len(data),
                "sha256":hashlib.sha256(data).hexdigest()})
        elif typ in ("text/plain","text/html") and disp in (None,"inline"):
            if typ in bodies:raise MimeEvidenceError("Duplicate body type")
            try:
                text=data.decode(part.get_content_charset() or "utf-8",errors="strict")
            except (UnicodeError,LookupError) as exc:
                raise MimeEvidenceError("Unknown body charset") from exc
            bodies[typ]=text.replace("\r\n","\n")
        else:raise MimeEvidenceError("Unrecognized MIME part")
    if not bodies:raise MimeEvidenceError("Missing body")
    if len({(a["name"],a["sha256"]) for a in attachments})!=len(attachments):
        raise MimeEvidenceError("Duplicate attachments")
    return {"body_text":bodies.get("text/plain",""),
            "body_html":bodies.get("text/html",""),
            "attachments":attachments}

def evidence(raw:bytes):
    """Hashes only; do not disclose any body or attachment bytes to CRM."""
    data=digest(raw)
    return {"version":1,
        "body_text_sha256":hashlib.sha256(data["body_text"].encode("utf-8")).hexdigest(),
        "body_html_sha256":hashlib.sha256(data["body_html"].encode("utf-8")).hexdigest(),
        "attachments":data["attachments"]}

def approved_evidence(row,manifest):
    """Mirror decoded MIME newline normalization and final newline exactly.

    RFC 5322 MIME parts normalize CRLF to LF when read back from Sent;
    comparing their digest against the unnormalized CRM editor CRLF bytes
    falsely treats the same approved HTML as different physical content.
    """
    def serialized_text(value):
        value=str(value or "").replace("\r\n","\n")
        return value+("\n" if not value.endswith("\n") else "") if value else ""
    return {"version":1,
        "body_text_sha256":hashlib.sha256(serialized_text(row.get("body_text")).encode()).hexdigest(),
        "body_html_sha256":hashlib.sha256(serialized_text(row.get("body_html")).encode()).hexdigest(),
        "attachments":[{"name":x["name"],"size":x["size"],"sha256":x["sha256"]}
                       for x in manifest]}


def strip_sent_archive_tracking_pixels(html:str|None)->str:
    raw=str(html or "")
    if not raw or not _SENT_ARCHIVE_TRACKING_PIXEL_RE.search(raw):
        return raw
    return _SENT_ARCHIVE_TRACKING_PIXEL_RE.sub("",raw)


def approved_evidence_matches(actual,row,manifest)->bool:
    """Verify Sent IMAP MIME digest against approved content.

    Matches exact approved HTML OR the exact HTML with only our own 1x1
    open-tracking pixel stripped during IMAP Sent archival. Any other HTML,
    text, or attachment difference still fails closed.
    """
    expected=approved_evidence(row,manifest)
    if actual==expected:
        return True
    raw_html=str(row.get("body_html") or "")
    stripped_html=strip_sent_archive_tracking_pixels(raw_html)
    if stripped_html!=raw_html:
        stripped_row=dict(row)
        stripped_row["body_html"]=stripped_html
        if actual==approved_evidence(stripped_row,manifest):
            return True
    return False
