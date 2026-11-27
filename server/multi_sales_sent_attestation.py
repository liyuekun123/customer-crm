"""Signed, nonce-bound Sent history attestation using existing M710 Ed25519 keys."""
import time
import re

MESSAGE_ID_CRITERION=re.compile(r'HEADER Message-ID "<[^"\r\n]{1,250}>"\Z')
import multi_sales_imap_attestation_m710 as M

def _statement(data,account_id,mailbox_id,nonce,criterion,issued_at):
    if (not isinstance(data,dict) or data.get("ok") is not True
        or data.get("status")!="history_search"
        or not isinstance(data.get("items"),list)
        or not isinstance(data.get("total_matches"),int)
        or data.get("folder")!="Sent"
        or not isinstance(criterion,str) or not MESSAGE_ID_CRITERION.fullmatch(criterion)
        or not M.NONCE_PATTERN.fullmatch(nonce or "")
        or not M.MAILBOX_PATTERN.fullmatch(mailbox_id or "")
        or not account_id):
        raise M.AttestationError("Invalid Sent evidence")
    return {"version":M.VERSION,"account_id":account_id,"mailbox_id":mailbox_id,
            "endpoint":"/imap/history-search","request_nonce":nonce,
            "folder":"Sent","criterion":criterion,"scan_sha256":M._hash(data),
            "issued_at":issued_at}

def sign(data,*,private_seed,account_id,mailbox_id,nonce,criterion):
    if "attestation" in data:raise M.AttestationError("Already signed")
    claim=_statement(data,account_id,mailbox_id,nonce,criterion,int(time.time()))
    key=M.Ed25519PrivateKey.from_private_bytes(private_seed)
    public=M.public_key_b64(private_seed)
    import base64
    return {**data,"attestation":{**claim,"key_id":M.key_id(public),
        "signature":base64.b64encode(key.sign(M._canonical(claim))).decode("ascii")}}

def verify(data,*,public_b64,account_id,mailbox_id,nonce,criterion):
    import base64
    if not isinstance(data,dict) or not isinstance(data.get("attestation"),dict):
        raise M.AttestationError("Unsigned Sent evidence")
    proof=data["attestation"]
    plain={k:v for k,v in data.items() if k!="attestation"}
    claim=_statement(plain,account_id,mailbox_id,nonce,criterion,proof.get("issued_at"))
    if {k:v for k,v in proof.items() if k not in ("key_id","signature") }!=claim:
        raise M.AttestationError("Sent attestation mismatch")
    ts=proof.get("issued_at")
    if type(ts) is not int or abs(int(time.time())-ts)>M.MAX_AGE:
        raise M.AttestationError("Expired Sent attestation")
    if proof.get("key_id")!=M.key_id(public_b64):
        raise M.AttestationError("Wrong pinned key")
    try:
        M.Ed25519PublicKey.from_public_bytes(base64.b64decode(public_b64,validate=True)).verify(
            base64.b64decode(proof["signature"],validate=True),M._canonical(claim))
    except (ValueError,TypeError,KeyError,M.InvalidSignature) as exc:
        raise M.AttestationError("Invalid Sent signature") from exc
    return plain
