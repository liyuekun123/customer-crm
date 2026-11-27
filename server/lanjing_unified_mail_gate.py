"""Single responsibility contract for Lanjing draft-quality vs send safety.

This module deliberately does not authorize delivery. Subjective linguistic
judgments are advisory; independently provable identity, product, recipient,
quotation, thread, approval and transport rules stay in their canonical
owning services. Legacy adapters must never turn advisories into hard stops.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable
import hashlib
import json

VERSION = "lanjing-unified-mail-gate-v1"
DOMAINS = {
    "G01": "customer_identity",
    "G02": "recipient_suppression_and_address",
    "G03": "sender_identity_and_account",
    "G04": "seller_product_and_material_facts",
    "G05": "quotation_and_regulatory_commitments",
    "G06": "thread_task_and_cadence",
    "G07": "human_approval_and_content_version",
    "G08": "transport_and_duplicate_prevention",
}

@dataclass(frozen=True)
class Finding:
    rule_id: str
    stage: str
    decision: str
    reason: str
    source: str = ""
    evidence_ref: str = ""
    recovery: str = ""

    def __post_init__(self):
        if self.rule_id[:3] not in DOMAINS:
            raise ValueError("unregistered mail rule domain")
        if self.decision not in {"pass", "advisory", "review_required", "hard_stop"}:
            raise ValueError("invalid mail rule decision")

def writing_advisories(*, stage: str, subject: str, body: str,
                       risk_flags: Iterable[str] = (), confidence=None,
                       repeated_referral=False, first_touch_opening=False):
    """Advisory output never prevents a reviewable draft from being saved."""
    notes = []
    if not str(subject or "").strip():
        notes.append(Finding("G07-DRAFT-SUBJECT",stage,"review_required",
                             "邮件主题尚未填写",recovery="编辑主题"))
    if not str(body or "").strip():
        notes.append(Finding("G07-DRAFT-BODY",stage,"review_required",
                             "邮件正文尚未填写",recovery="编辑正文"))
    for flag in list(risk_flags or [])[:10]:
        if str(flag or "").strip():
            notes.append(Finding("G04-AI-RISK-NOTE",stage,"advisory",
                                 str(flag)[:240],source="AI 自述风险"))
    if confidence is not None:
        try:
            if float(confidence)<0.75:
                notes.append(Finding("G04-AI-LOW-CONFIDENCE",stage,"advisory",
                                     "AI 自评置信度偏低，仅供人工参考",source="AI 自评分"))
        except (TypeError,ValueError):
            pass
    if repeated_referral:
        notes.append(Finding("G06-REFERRAL-STYLE",stage,"advisory",
                             "可能重复请求采购联系人，请结合历史回复检查",source="历史沟通"))
    if first_touch_opening:
        notes.append(Finding("G06-INTRO-STYLE",stage,"advisory",
                             "跟进邮件可能重复介绍发件人，请人工检查",source="文案提示"))
    return notes

def hard_fact(rule_id, stage, reason, *, evidence_ref, recovery):
    """A true hard block must identify independently checkable evidence."""
    if not evidence_ref or not recovery:
        raise ValueError("hard_stop requires evidence reference and recovery")
    return Finding(rule_id,stage,"hard_stop",reason,
                   evidence_ref=evidence_ref,recovery=recovery)

def serialize(findings):
    return [dict(rule_id=f.rule_id,stage=f.stage,decision=f.decision,
                 reason=f.reason,source=f.source,evidence_ref=f.evidence_ref,
                 recovery=f.recovery,version=VERSION) for f in findings]


def factual_review_key(conn,row):
    """Revalidation fingerprint: current draft, first-party business state,
    active seller master, buyer inbound source and rule version. Crucially,
    this is NOT permission to reuse a cached PASS at SMTP dispatch; every
    send MUST execute the actual independent safety gates afresh.
    """
    import email_outbox_service as OUTBOX
    import provider_efficiency_guard as PROVIDER
    customer_id=str(row.get('customer_id') or '')
    contact_id=str(row.get('contact_id') or '')
    inbound_id=str(row.get('reply_to_inbound_id') or '')
    customer=conn.execute('SELECT id,status,excluded,exclude_reason,merged_into,owner_user_id,updated_at '
                          'FROM customers WHERE id=?',(customer_id,)).fetchone()
    contact=conn.execute('SELECT id,email,is_do_not_send,verify_result,email_mx,verified_at,source '
                         'FROM contacts WHERE id=? AND customer_id=?',
                         (contact_id,customer_id)).fetchone() if contact_id else None
    inbound=conn.execute('SELECT id,message_id,subject,body_text,updated_at FROM email_inbound '
                         'WHERE id=? AND customer_id=?',
                         (inbound_id,customer_id)).fetchone() if inbound_id else None
    snapshot={
        'gate_version':VERSION,
        'provider_guard_version':PROVIDER.COPY_VERSION,
        'draft_hash':OUTBOX.compute_content_hash(row),
        'stored_hash':row.get('content_hash'),
        'customer':tuple(customer) if customer else None,
        'contact':tuple(contact) if contact else None,
        'inbound':tuple(inbound) if inbound else None,
        'seller_catalogue_revision':PROVIDER.seller_catalogue_revision(conn),
        'sender_identity_hash':row.get('sender_identity_hash'),
        'signature_snapshot_hash':row.get('signature_snapshot_hash'),
    }
    return hashlib.sha256(json.dumps(snapshot,sort_keys=True,default=str,
        ensure_ascii=False).encode()).hexdigest()
