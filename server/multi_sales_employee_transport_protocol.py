"""Account-bound signed control protocol for future independent SMTP workers.

This module has NO sender, web route, queue mutation, SMTP, mail credentials or
release toggle. A signed payload is not a send grant. The worker MUST check
current formal approval and immutable intent at enqueue and physical SMTP time.
Iris's 4193/legacy Alex's 4192 protocol remains unchanged.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import sqlite_connection_policy as SQLITE
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DOMAIN=b"lanjing.employee.private-mail.control.v1"
VERSION="lanjing-employee-mail-control-v1"
PREFIX="/_internal/employee-mail/"
OPS=frozenset(("enqueue","immediate","receipt","cancel"))
MAX_BODY=196608
MAX_SKEW=30
MIN_KEY_BYTES=32
# 4193 is the new unified owner-routed hub; legacy 4200-4215 workers stay
# valid until their individual account cutovers are audited. The same HTTP
# port does NOT imply a shared queue, password, mailbox or sending lease.
ALLOWED_PORTS=frozenset((4193,*range(4200,4216)))
EMAIL_ID=re.compile(r"EML-[A-Za-z0-9_-]{1,90}\Z")
IDENTIFIER=re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
STAFF=re.compile(r"usr_[A-Za-z0-9_-]{1,100}\Z")
EMAIL=re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@lanjingchemical\.com\Z")
HASH=re.compile(r"[a-f0-9]{64}\Z")
HEADERS=("x-lanjing-employee-actor","x-lanjing-employee-time",
         "x-lanjing-employee-mac")
PAYLOAD_FIELDS=frozenset(("external_id","request_hash","send_at_beijing",
    "expected_sender","approved","to","cc","subject","body","html",
    "attachments","in_reply_to","references"))


class ControlAuthError(ValueError):
    pass


@dataclass(frozen=True)
class Identity:
    owner_user_id:str
    mailbox_account_id:str
    sender:str
    endpoint:str

    def validate(self):
        if (not isinstance(self.owner_user_id,str)
                or not isinstance(self.mailbox_account_id,str)
                or not isinstance(self.sender,str)
                or not isinstance(self.endpoint,str)
                or not STAFF.fullmatch(self.owner_user_id)
                or not IDENTIFIER.fullmatch(self.mailbox_account_id)
                or not EMAIL.fullmatch(self.sender)
                or self.sender!=self.sender.lower()):
            raise ControlAuthError("Invalid immutable owner/account/sender")
        parsed=urlsplit(self.endpoint or "")
        try:
            port=parsed.port
        except ValueError as exc:
            raise ControlAuthError("Invalid independent worker endpoint") from exc
        if (parsed.scheme!="http" or parsed.netloc!=f"127.0.0.1:{port}"
                or port not in ALLOWED_PORTS or parsed.path or parsed.query
                or parsed.fragment or parsed.username or parsed.password):
            raise ControlAuthError("Legacy or external worker port forbidden")
        return self

    @property
    def slot(self):
        self.validate()
        raw="LANJING|employee-mail-v1|"+self.owner_user_id+"|"+self.mailbox_account_id+"|"+self.sender+"|"+self.endpoint
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def target(identity:Identity,operation:str,email_id:str)->str:
    identity.validate()
    if not isinstance(operation,str) or operation not in OPS or not isinstance(email_id,str) or not EMAIL_ID.fullmatch(email_id):
        raise ControlAuthError("Invalid employee operation/email ID")
    return PREFIX+identity.mailbox_account_id+"/"+operation+"/"+email_id


def _message(data:dict,identity:Identity,op:str,email_id:str):
    if not isinstance(data,dict):
        raise ControlAuthError("Signed control body must be an object")
    if op in ("enqueue","immediate"):
        if set(data)!=PAYLOAD_FIELDS:
            raise ControlAuthError("Incomplete signed CRM-approved MIME envelope")
        if (data.get("external_id")!=email_id or data.get("approved") is not True
                or data.get("expected_sender")!=identity.sender
                or not HASH.fullmatch(str(data.get("request_hash") or ""))
                or not isinstance(data.get("attachments"),list)
                or not isinstance(data.get("references"),list)
                or not all(isinstance(x,str) for x in data["references"])
                or not all(isinstance(x,str) for x in data["attachments"])):
            raise ControlAuthError("Signed frozen mail differs from owner/sender")
        schedule=data.get("send_at_beijing")
        if op=="enqueue" and (not isinstance(schedule,str) or not schedule or len(schedule)>40):
            raise ControlAuthError("Scheduled mail requires exact approved time")
        if op=="immediate" and schedule not in ("",None):
            raise ControlAuthError("Immediate reply cannot contain a send schedule")
    elif op=="cancel":
        if (set(data)!={"external_id","request_hash","remote_msgid"}
                or data.get("external_id")!=email_id
                or not HASH.fullmatch(str(data.get("request_hash") or ""))
                or not isinstance(data.get("remote_msgid"),str)
                or not 1<=len(data["remote_msgid"])<=256):
            raise ControlAuthError("Cancel requires exact previously accepted job proof")
    elif op=="receipt" and data:
        raise ControlAuthError("Receipt is GET only and has no body")


def envelope(identity:Identity,op:str,email_id:str,payload:dict)->dict:
    target(identity,op,email_id)
    _message(payload,identity,op,email_id)
    return {"version":VERSION,"company_id":"LANJING",
            "owner_user_id":identity.owner_user_id,
            "mailbox_account_id":identity.mailbox_account_id,
            "sender":identity.sender,"endpoint":identity.endpoint,
            "operation":op,"email_id":email_id,"payload":payload}


def canonical(data:dict,identity:Identity)->bytes:
    if (not isinstance(data,dict)
            or set(data)!={"version","company_id","owner_user_id",
                "mailbox_account_id","sender","endpoint","operation","email_id","payload"}
            or data.get("version")!=VERSION or data.get("company_id")!="LANJING"
            or data.get("owner_user_id")!=identity.owner_user_id
            or data.get("mailbox_account_id")!=identity.mailbox_account_id
            or data.get("sender")!=identity.sender or data.get("endpoint")!=identity.endpoint):
        raise ControlAuthError("Control envelope identity/version mismatch")
    op=data.get("operation")
    email_id=data.get("email_id")
    target(identity,op,email_id)
    _message(data.get("payload"),identity,op,email_id)
    try:
        raw=json.dumps(data,sort_keys=True,separators=(",",":"),
                       ensure_ascii=True,allow_nan=False).encode("ascii")
    except (TypeError,ValueError,UnicodeError) as exc:
        raise ControlAuthError("Uncanonicalizable control envelope") from exc
    if len(raw)>MAX_BODY:
        raise ControlAuthError("Signed control envelope too large")
    return raw


def _key(root_key:bytes,identity:Identity)->bytes:
    if not isinstance(root_key,bytes) or len(root_key)<MIN_KEY_BYTES:
        raise ControlAuthError("Per-account Keychain transport key unavailable")
    return hmac.new(root_key,DOMAIN+b"\n"+identity.slot.encode("ascii"),hashlib.sha256).digest()


def _mac(method:str,path:str,actor:str,stamp:int,body:bytes,
         identity:Identity,root_key:bytes)->str:
    if not isinstance(actor,str) or not STAFF.fullmatch(actor) or actor!=identity.owner_user_id:
        raise ControlAuthError("Signed employee actor not current owner")
    op,eid=_parse_target(identity,path)
    if method!=("GET" if op=="receipt" else "POST"):
        raise ControlAuthError("Invalid signed control HTTP method")
    if op=="receipt" and body:
        raise ControlAuthError("Receipt reads never carry request body")
    material="\n".join((method,path,actor,str(stamp),identity.slot,
                        hashlib.sha256(body).hexdigest())).encode("utf-8")
    return hmac.new(_key(root_key,identity),material,hashlib.sha256).hexdigest()


def _parse_target(identity:Identity,path:str):
    identity.validate()
    if not isinstance(path,str) or not path.startswith(PREFIX):
        raise ControlAuthError("Invalid mailbox control route")
    fragments=path[len(PREFIX):].split("/")
    if len(fragments)!=3:
        raise ControlAuthError("Invalid mailbox control route")
    account,op,eid=fragments
    if account!=identity.mailbox_account_id or path!=target(identity,op,eid):
        raise ControlAuthError("Control route is not bound to this account")
    return op,eid


def signed_headers(identity:Identity,method:str,path:str,actor:str,body:bytes,
                   root_key:bytes,*,timestamp:int|None=None)->dict:
    if not isinstance(body,bytes) or len(body)>MAX_BODY:
        raise ControlAuthError("Invalid control body")
    op,eid=_parse_target(identity,path)
    if op!="receipt":
        try: parsed=json.loads(body)
        except (TypeError,ValueError) as exc:
            raise ControlAuthError("Signed body is not JSON") from exc
        if body!=canonical(parsed,identity) or parsed.get("operation")!=op or parsed.get("email_id")!=eid:
            raise ControlAuthError("Signed control body differs from frozen request")
    elif body:
        raise ControlAuthError("Receipt has no body")
    stamp=int(time.time()) if timestamp is None else int(timestamp)
    return {HEADERS[0]:actor,HEADERS[1]:str(stamp),
            HEADERS[2]:_mac(method,path,actor,stamp,body,identity,root_key)}


def verify(identity:Identity,method:str,path:str,headers,body:bytes,
           root_key:bytes,*,now:int|None=None):
    if not isinstance(body,bytes) or len(body)>MAX_BODY:
        raise ControlAuthError("Invalid signed transport body")
    op,eid=_parse_target(identity,path)
    raw=str(headers.get(HEADERS[1],""))
    if not re.fullmatch(r"[0-9]{10,12}",raw):
        raise ControlAuthError("Invalid signed timestamp")
    stamp=int(raw)
    if abs((int(time.time()) if now is None else int(now))-stamp)>MAX_SKEW:
        raise ControlAuthError("Expired mailbox assertion")
    actor=str(headers.get(HEADERS[0],""))
    expected=_mac(method,path,actor,stamp,body,identity,root_key)
    if not hmac.compare_digest(str(headers.get(HEADERS[2],"")),expected):
        raise ControlAuthError("Per-account transport MAC mismatch")
    if op=="receipt":
        if body:raise ControlAuthError("Receipt route does not take a body")
        return {"operation":op,"email_id":eid,"actor":actor,"identity":identity}
    try:parsed=json.loads(body)
    except (TypeError,ValueError) as exc:
        raise ControlAuthError("Non-JSON signed control request") from exc
    if (body!=canonical(parsed,identity) or parsed["operation"]!=op
            or parsed["email_id"]!=eid):
        raise ControlAuthError("Noncanonical or mismatched signed control")
    return {"operation":op,"email_id":eid,"actor":actor,"identity":identity,
            "payload":parsed["payload"]}


def authorize_current(conn:sqlite3.Connection,identity:Identity,verified:dict,*,repository=None)->dict:
    """Re-check formal approved mail + durable intent; never mutate or send.

    This is *in addition* to transport HMAC verification, not a substitute.
    Called at worker ingress AND again at physical SMTP boundary.
    """
    identity.validate()
    if (verified.get("identity")!=identity or
            verified.get("actor")!=identity.owner_user_id):
        raise ControlAuthError("Signed assertion does not belong to the worker")
    email_id=verified.get("email_id")
    op=verified.get("operation")
    target(identity,op,email_id)
    actor=identity.owner_user_id
    if repository is not None and (repository.conn is not conn or op!="receipt"):
        raise ControlAuthError("Receipt-only evidence port required")
    row=repository.receipt_identity(email_id,actor,identity.mailbox_account_id) if repository else conn.execute("""SELECT e.*,u.username,u.role,u.status AS user_status,
          c.address_normalized,c.enabled,c.verification_status,
          c.company_id,c.channel,b.permission,b.active AS binding_active,
          p.status AS transport_status,p.transport_key
      FROM email_outbox e
      JOIN crm_users u ON u.id=e.sales_owner_user_id
      JOIN channel_accounts c ON c.id=e.mailbox_account_id
      JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=u.id
      LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
      WHERE e.id=? AND e.sales_owner_user_id=? AND e.mailbox_account_id=?
      AND b.permission='owner' AND b.active=1 LIMIT 2""",
      (email_id,actor,identity.mailbox_account_id)).fetchall()
    if len(row)!=1:
        raise ControlAuthError("No single verified personal CRM source")
    current=dict(row[0])
    unified=identity.endpoint=='http://127.0.0.1:4193'
    if ((not unified and current["username"]!=identity.sender)
            or current["role"] not in (("admin","sales") if unified else ("sales",))
            or current["company_id"]!="LANJING" or current["channel"]!="email"
            or current["address_normalized"]!=identity.sender
            or current["transport_key"]!=identity.endpoint):
        raise ControlAuthError("Account/owner/endpoint mismatch")
    if current["user_status"]!="active":
        # Suspended employees cannot use this personal control channel.
        # Administrative reconciliation must use its own signed grant.
        raise ControlAuthError("Signed employee is not active")
    if op=="receipt":
        # Read-only receipt never grants outbound authorization.
        return {"ok":True,"email_id":email_id,"operation":op,
                "owner_user_id":actor,"mailbox_account_id":identity.mailbox_account_id,
                "allowed_to_send":False}
    if op=="cancel":
        intent=conn.execute("""SELECT state,approved_content_hash,remote_msgid
          FROM personal_email_handoff_intents WHERE email_id=?
          AND sales_owner_user_id=? AND mailbox_account_id=?""",
          (email_id,actor,identity.mailbox_account_id)).fetchone()
        payload=verified["payload"]
        if (not intent or intent["state"]!="cancel_requested"
                or intent["approved_content_hash"]!=payload.get("request_hash")
                or intent["remote_msgid"]!=payload.get("remote_msgid")):
            raise ControlAuthError("Cancel has no exact accepted personal job")
        return {"ok":True,"email_id":email_id,"operation":op,
                "owner_user_id":actor,"mailbox_account_id":identity.mailbox_account_id,
                "allowed_to_send":False}

    if (current["enabled"]!=1
            or current["verification_status"]!="verified"
            or current["transport_status"]!="ready"):
        raise ControlAuthError("Active and verified sender service required")
    if (current["approval_status"]!="approved"
            or current["status"]!="approved" or not current["approved_at"]
            or current["approved_by_user_id"]!=actor
            or current["review_held_at"] or current["sent_at"]
            or current["smtp_message_id"] or current["email_mcp_msgid"]):
        raise ControlAuthError("Personal approved source is no longer current")
    if op=="enqueue":
        intent=conn.execute("""SELECT state,mailbox_account_id,
                   sales_owner_user_id,approved_content_hash,send_at_beijing
          FROM personal_email_handoff_intents WHERE email_id=?""",
          (email_id,)).fetchone()
        if (not intent or intent["state"]!="in_flight"
                or intent["mailbox_account_id"]!=identity.mailbox_account_id
                or intent["sales_owner_user_id"]!=actor
                or intent["approved_content_hash"]!=verified["payload"].get("request_hash")
                or intent["send_at_beijing"]!=verified["payload"].get("send_at_beijing")):
            raise ControlAuthError("No matching durable scheduled handoff intent")
    elif op=="immediate":
        if current["send_at_beijing"] or not current["reply_to_inbound_id"]:
            raise ControlAuthError("Immediate send requires a real parent inbound reply")
        intent=conn.execute("""SELECT state,mailbox_account_id,
                    sales_owner_user_id,approved_content_hash
          FROM personal_email_immediate_intents WHERE email_id=?""",
          (email_id,)).fetchone()
        if (not intent or intent["state"]!="in_flight"
                or intent["mailbox_account_id"]!=identity.mailbox_account_id
                or intent["sales_owner_user_id"]!=actor
                or intent["approved_content_hash"]!=verified["payload"].get("request_hash")):
            raise ControlAuthError("No matching one-use immediate send intent")
    import multi_sales_iris_dispatch_proof as PROOF
    try:
        proof=PROOF.verify(conn,verified["payload"],
            mode="schedule" if op=="enqueue" else "send",
            worker_sender=identity.sender,worker_endpoint=identity.endpoint)
    except (PROOF.ApprovalProofError,KeyError,ValueError,sqlite3.Error) as exc:
        raise ControlAuthError("Current CRM human approval or MIME proof refused") from exc
    return {"ok":True,"email_id":email_id,"operation":op,
            "owner_user_id":actor,"mailbox_account_id":identity.mailbox_account_id,
            "approved_content_hash":proof["approved_content_hash"],
            "allowed_to_send":False,"requires_physical_smtp_proof":True}


def authorize_live(db_path:Path,identity:Identity,verified:dict):
    """Read current CRM from immutable formal path, never open a write DB."""
    try:
        with closing(SQLITE.read_only(Path(db_path), timeout=6)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return authorize_current(conn,identity,verified)
    except (sqlite3.Error,OSError) as exc:
        raise ControlAuthError("Formal CRM read-only identity check failed") from exc
