"""Email Outbox content hashing and approval invariants.

The approved version is bound to a deterministic SHA-256 over exactly the fields that
change what/when is sent.  Linkage fields (customer/contact/task ids) are intentionally
excluded: changing CRM associations must not silently alter the approved message.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from email.utils import getaddresses
from pathlib import Path
import luoke_business_context as LBC
from typing import Any, Mapping

import email_attachment_service as EAS
import emailcheck as EC
from db import now_str


HASH_FIELDS = (
    "to_addr",
    "cc",
    "subject",
    "body_text",
    "body_html",
    "attachments_json",
    "send_at_beijing",
    "reply_to_inbound_id",
    "in_reply_to",
    "references_json",
)

_STOPPED_CUSTOMER_STATUSES = {"暂停", "无效联系人", "不再开发"}
_BAD_VERIFY_RESULTS = {"退信", "无MX", "语法非法", "封禁"}
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QUOTE_CC = (
    ("irissun@luokechem.com", "judyjiang@luokechem.com")
    if LBC.PUBLIC_BRAND == "luoke" else ()
)
_INTERNAL_EMAIL_DOMAINS = frozenset({"luokechem.com", "lanjingchemical.com"})
_MONEY_RE = re.compile(
    r"(?i)(?:\b(?:USD|EUR|GBP|CNY|RMB|JPY|THB|INR)\b\s*\d+(?:\.\d+)?|[$€£]\s*\d+(?:\.\d+)?)"
)
_QUOTE_CONTEXT_RE = re.compile(
    r"(?i)\b(?:quote|quotation|quoted|offer|price|pricing|FOB|CIF|CFR|EXW)\b|报价"
)
_UNRESOLVED_QUOTE_PRICE_RE = re.compile(
    r"(?i)\b(?:USD|EUR|GBP|CNY|RMB)\s*_{2,}\s*/\s*(?:kg|mt|ton|tonne|lb)\b"
)


def is_price_quote(subject: Any, body_text: Any, body_html: Any = None) -> bool:
    """Recognize an actual price quote, excluding generic first-contact pricing language."""
    text = "\n".join(str(x or "") for x in (subject, body_text, body_html))
    return bool(_MONEY_RE.search(text) and _QUOTE_CONTEXT_RE.search(text))


def with_default_quote_cc(cc: Any, subject: Any, body_text: Any, body_html: Any = None) -> str | None:
    """Keep existing CCs and append the internal quote recipients for concrete quotes."""
    raw = str(cc or "").strip()
    if not is_price_quote(subject, body_text, body_html):
        return raw or None
    addresses = [(addr or "").strip() for _, addr in getaddresses([raw]) if (addr or "").strip()]
    seen = {addr.lower() for addr in addresses}
    for addr in DEFAULT_QUOTE_CC:
        if addr.lower() not in seen:
            addresses.append(addr)
            seen.add(addr.lower())
    return ", ".join(addresses) or None


def has_unresolved_quote_price(body_text: Any, body_html: Any = None) -> bool:
    text = "\n".join(str(x or "") for x in (body_text, body_html))
    return bool(_UNRESOLVED_QUOTE_PRICE_RE.search(text))


def signature_payload_consistent(row: Mapping[str, Any], conn=None,*,identity_repository=None) -> bool:
    """Match both MIME alternatives against this draft's legitimate signature.

    When a connection is provided, never trust stale worker module globals.
    A global default change is prospective: existing drafts may retain their
    historical default if an audit entry proves it was in force when created.
    Frozen account-owned drafts instead use their own mailbox signature.
    """
    signature_text = LBC.EMAIL_SIGNATURE_TEXT
    signature_html = LBC.EMAIL_SIGNATURE_HTML
    if conn is not None and LBC.PUBLIC_BRAND == "lanjing":
        if row.get("mailbox_account_id"):
            import multi_sales_mailbox as MAILBOX
            try:
                personal = MAILBOX.signature_snapshot(conn, row["mailbox_account_id"],**({"repository":identity_repository} if identity_repository is not None else {}))
            except MAILBOX.MailboxIdentityError:
                return False
            signature_text, signature_html = (
                personal["signature_text"], personal["signature_html"])
        else:
            setting = conn.execute(
                "SELECT signature_text,signature_html FROM email_signature_settings "
                "WHERE company_id='LANJING'"
            ).fetchone()
            if not setting:
                return False
            signature_text, signature_html = (
                setting["signature_text"], setting["signature_html"])
    text_authored = str(row.get("body_text") or "").split(
        "------------------ Original Message ------------------", 1
    )[0].rstrip()
    html_authored = str(row.get("body_html") or "").split("<blockquote", 1)[0]
    def matches(text: str, html: str) -> bool:
        return bool(text.strip() and html.strip()
                    and text_authored.endswith(text.strip())
                    and html.strip() in html_authored)
    if matches(signature_text, signature_html):
        return True
    if conn is not None and LBC.PUBLIC_BRAND == "lanjing" and row.get("mailbox_account_id"):
        import multi_sales_mailbox as MAILBOX
        try:
            owner_id = row.get("sales_owner_user_id")
            if owner_id:
                mbx = MAILBOX.bound_mailbox(
                    conn, owner_id, row["mailbox_account_id"], for_send=False,
                    **({"repository": identity_repository} if identity_repository is not None else {}),
                )
                if MAILBOX.signature_belongs_to_mailbox(row, mbx):
                    return True
        except MAILBOX.MailboxIdentityError:
            pass
    if conn is None or LBC.PUBLIC_BRAND != "lanjing" or row.get("mailbox_account_id"):
        return False
    # Historical account-less drafts retain their original template. Restrict
    # each candidate to the signed audit's old version *before* that change,
    # so drafts created after the new default cannot silently use an old one.
    created = str(row.get("created_at") or "")
    if not created:
        return False
    import email_signature_service as SIGNATURE
    try:
        history = conn.execute("""
            SELECT old_value,changed_at FROM change_log
             WHERE entity='email_signature_settings' AND entity_id='LANJING'
               AND field='signature_text' AND changed_at>=?
             ORDER BY changed_at DESC
        """, (created,)).fetchall()
    except sqlite3.OperationalError:
        return False
    for old in history:
        historical = str(old["old_value"] or "").strip()
        if historical and any(matches(
                historical, SIGNATURE.render_signature_html(historical, show))
                for show in (False, True)):
            return True
    return False


def outbound_closing_errors(row: Mapping[str, Any], conn=None,*,identity_repository=None) -> list[str]:
    """Ensure OUR sign-off appears in both MIME alternatives, not a quote.

    For replies, the quoted customer's own 'Best regards' must never count.
    Unlike silent SMTP mutation, rejecting a stale draft preserves the exact
    content hash the user reviewed and approved.
    """
    if LBC.PUBLIC_BRAND != "lanjing":
        return []
    plain = str(row.get("body_text") or "").split(
        "------------------ Original Message ------------------", 1
    )[0]
    html = re.split(
        r"(?is)<(?:blockquote\b|div\b[^>]*class\s*=\s*['\"][^'\"]*gmail_quote)",
        str(row.get("body_html") or ""), maxsplit=1,
    )[0]
    signature = LBC.EMAIL_SIGNATURE_TEXT.strip()
    html_signature = LBC.EMAIL_SIGNATURE_HTML.strip()
    # A frozen mailbox account, not the user's name/ID, determines which
    # signature applies. Previously usr_alex was hard-coded out of the
    # independent-mailbox path, so an admin with a bound mailbox could pass
    # the legacy closing check instead of validating their own saved
    # signature. Every role follows the same account-bound rule.
    personal_sender=bool(row.get("mailbox_account_id"))
    if personal_sender:
        # An account-bound sender uses that mailbox's saved signature.
        # Legacy account-less drafts retain the existing global signature.
        # Without a trusted DB connection, fail closed.
        if conn is None:
            return ["缺少本人邮箱签名核验数据库连接"]
        import multi_sales_mailbox as PERSONAL_MAIL
        try:
            personal=(PERSONAL_MAIL.signature_snapshot(conn,row["mailbox_account_id"],repository=identity_repository)
                      if identity_repository is not None else PERSONAL_MAIL.signature_snapshot(conn,row["mailbox_account_id"]))
            signature=personal["signature_text"].strip()
            html_signature=personal["signature_html"].strip()
        except PERSONAL_MAIL.MailboxIdentityError:
            return ["本人独立邮件签名不存在"]
    if personal_sender:
        if plain.rstrip().endswith(signature) and html_signature and html_signature in html:
            plain=plain.rstrip()[:-len(signature)]
            html=html.replace(html_signature,"",1)
        else:
            import multi_sales_mailbox as PERSONAL_MAIL
            try:
                owner_id = row.get("sales_owner_user_id")
                mbx = (PERSONAL_MAIL.bound_mailbox(
                    conn, owner_id, row["mailbox_account_id"], for_send=False,
                    **({"repository": identity_repository} if identity_repository is not None else {}),
                ) if owner_id else None)
            except PERSONAL_MAIL.MailboxIdentityError:
                mbx = None
            if mbx and PERSONAL_MAIL.signature_belongs_to_mailbox(row, mbx):
                return []
            if not plain.rstrip().endswith(signature):
                return ["邮件正文没有本人签名身份"]
            return ["邮件 HTML 没有本人签名身份"]
    else:
        if signature and signature in plain:
            plain = plain.split(signature, 1)[0]
        if html_signature and html_signature in html:
            html = html.split(html_signature, 1)[0]
    # The fixed closing is rendered by LBC's sign-off/signature component.
    # Check the actual trailing sign-off structure, NOT regex occurrence
    # counts: legitimate quoted/inline text can contain the same words.
    from html import unescape
    plain_has_closing=plain.rstrip().endswith("Best regards,")
    visible_html=unescape(re.sub(r"(?is)<[^>]+>"," ",html))
    visible_html=re.sub(r"\s+"," ",visible_html).strip()
    html_has_closing=visible_html.endswith("Best regards,")
    errors = []
    if not plain_has_closing:
        errors.append("澜晶邮件的纯文本结尾未使用统一签名组件生成的 Best regards 落款")
    if not html_has_closing:
        errors.append("澜晶邮件 HTML 结尾未使用统一签名组件生成的 Best regards 落款")
    return errors


def is_internal_address(addr: Any) -> bool:
    value = str(addr or "").strip().lower()
    return value.count("@") == 1 and value.rsplit("@", 1)[1] in _INTERNAL_EMAIL_DOMAINS


def _attachments(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except json.JSONDecodeError:
            return []
    if not isinstance(value, (list, tuple)):
        return []
    return [str(x) for x in value]


def canonical_content(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return the unambiguous canonical payload used by content_hash.

    None and empty are equivalent for scalar envelope fields.  Body whitespace is
    preserved; attachment order is preserved because it is part of the send payload.
    """
    payload = {
        "to_addr": row.get("to_addr") or "",
        "cc": row.get("cc") or "",
        "subject": row.get("subject") or "",
        "body_text": row.get("body_text") or "",
        "body_html": row.get("body_html") or "",
        "attachments": _attachments(
            row.get("attachments_json") if row.get("attachments_json") is not None
            else row.get("attachments")
        ),
        "send_at_beijing": row.get("send_at_beijing") or "",
        "reply_to_inbound_id": row.get("reply_to_inbound_id") or "",
        "in_reply_to": row.get("in_reply_to") or "",
        "references": _attachments(row.get("references_json") or "[]"),
    }
    # Existing Alex-approved hashes are byte-identical when no explicit
    # account_id exists. New multi-user drafts bind sender + signature into
    # the human-approved version; sender changes cannot retain approval.
    if row.get("mailbox_account_id"):
        payload.update({
            "mailbox_account_id": row["mailbox_account_id"],
            "sales_owner_user_id": row.get("sales_owner_user_id") or "",
            "sender_identity_hash": row.get("sender_identity_hash") or "",
            "signature_snapshot_hash": row.get("signature_snapshot_hash") or "",
        })
    return payload


def compute_content_hash(row: Mapping[str, Any]) -> str:
    payload = json.dumps(
        canonical_content(row),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def approval_valid(row: Mapping[str, Any]) -> bool:
    """Fail closed unless stored/current/approved hashes all describe identical bytes."""
    computed = compute_content_hash(row)
    return (
        row.get("approval_status") == "approved"
        and bool(row.get("content_hash"))
        and bool(row.get("approved_content_hash"))
        and computed == row.get("content_hash") == row.get("approved_content_hash")
    )


def recipient_addresses(row: Mapping[str, Any]) -> list[str]:
    """Parse To + CC into normalized mailbox addresses without changing hash semantics."""
    pairs = getaddresses([row.get("to_addr") or "", row.get("cc") or ""])
    out: list[str] = []
    seen: set[str] = set()
    for _, addr in pairs:
        addr = (addr or "").strip().lower()
        if addr and addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def resolve_attachments(row: Mapping[str, Any]) -> list[str]:
    """Resolve stored attachment names to absolute files for the email service."""
    resolved: list[str] = []
    for raw in canonical_content(row)["attachments"]:
        p = Path(raw).expanduser()
        candidates = [p] if p.is_absolute() else [
            _PROJECT_ROOT / p,
            _PROJECT_ROOT / "customer-crm" / p,
        ]
        hit = next((x for x in candidates if x.is_file()), None)
        if not hit:
            raise FileNotFoundError(f"附件不存在: {raw}")
        resolved.append(str(hit.resolve()))
    return resolved


def successful_sibling_dispatch(conn, row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return another successfully dispatched email for the same CRM task.

    One CRM task represents one outbound email action. Draft/replacement rows may coexist,
    but once any sibling has real sent evidence no other row for that task may dispatch.
    """
    task_id = str(row.get("task_id") or "").strip()
    email_id = str(row.get("id") or "").strip()
    if not task_id:
        return None
    hit = conn.execute(
        """SELECT id,status,sent_at,crm_event_id,smtp_status
           FROM email_outbox
           WHERE task_id=? AND id<>?
             AND (
               status IN ('sent','sent_archive_failed')
               OR sent_at IS NOT NULL
               OR crm_event_id IS NOT NULL
               OR smtp_status='sent'
             )
           ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC
           LIMIT 1""",
        (task_id, email_id),
    ).fetchone()
    return dict(hit) if hit else None


def _verified_user_editor_origin(conn, row: Mapping[str, Any],*,repository=None) -> bool:
    """Classify authentic CRM editor drafts for recipient MX/form evidence.

    This is NOT an email approval/AI-provenance requirement. Manual editor
    and verified web form reply modules need a trustworthy classification so
    they can apply their own technical recipient checks correctly.
    """
    if conn is None or not all(row.get(k) for k in
                               ("id", "customer_id", "created_at", "to_addr")):
        return False
    if (row.get("ai_provider") or row.get("ai_prompt_version")
            or row.get("ai_context_hash") or row.get("ai_model")):
        return False
    try:
        meta=json.loads(row.get("ai_metadata_json") or "{}")
        if not isinstance(meta,dict):
            return False
        auth=meta.get("manual_recipient_authorization")
        if not isinstance(auth,dict) or auth.get("source")!="crm_user_editor":
            return False
        from approval_evidence_repository import EvidenceRepository
        created=(repository or EvidenceRepository(conn)).editor_origin(row["id"],row["created_at"])
        return bool(created)
    except (TypeError,ValueError,sqlite3.DatabaseError):
        return False


def mandatory_ai_source_errors(row: Mapping[str, Any], conn=None,*,repository=None) -> list[str]:
    """Legacy function name retained for compatibility; NO origin requirement.

    Manually written, revised, old-template and imported drafts are all
    eligible for ordinary human approval. Preserve true source metadata
    only for auditing, never as a gate. The independent technical claims
    review for AI-generated first-touch content remains active.
    """
    if LBC.PUBLIC_BRAND != "lanjing":
        return []
    if str(row.get("ai_provider") or "").strip().casefold() in ("codex","http","antigravity"):
        import first_touch_evidence_brief as GRADE_EVIDENCE
        import first_touch_business_quality as BUSINESS_SCOPE
        return (GRADE_EVIDENCE.approval_grade_errors(conn,row,repository=repository)+
                BUSINESS_SCOPE.draft_errors(conn,row))
    return []




def task_purpose_errors(conn, row: Mapping[str, Any], *, repository=None) -> list[str]:
    """No first-contact AI copy may be approved as a quotation follow-up."""
    if LBC.PUBLIC_BRAND != "lanjing" or not row.get("task_id"):
        return []
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    task=store.purpose_task(row["task_id"])
    if not task or task["customer_id"]!=row.get("customer_id"):
        return ["邮件关联待办缺失或客户不匹配"]
    if (task["task_type"]=="opportunity_follow_quote_sample"
            and str(row.get("ai_prompt_version") or "").startswith(
                "initial-outreach-")):
        return ["这封邮件是已报价商机的跟进任务，但错误使用首次开发 AI；"
                "必须取消旧待审稿并由跟进 AI 重新生成，禁止批准或发送"]
    if task["task_type"] == "lanjing_development_followup":
        # The generic and Lanjing engines may both have sent earlier stages.
        # This common approval/dispatch gate uses real SMTP sends, not labels.
        import lanjing_development_followup_service as LJ_CADENCE
        return LJ_CADENCE.stage_validation_errors(conn, row,repository=store)
    return []


def company_parallel_first_touch_errors(conn, row: Mapping[str, Any]) -> list[str]:
    """Fail closed on legacy parallel-person drafts, including approved schedules."""
    if LBC.PUBLIC_BRAND != 'lanjing':
        return []
    version = str(row.get('ai_prompt_version') or '')
    if version.startswith('lanjing-sequential-contact-'):
        import lanjing_sequential_contact_policy as SEQUENTIAL
        verdict=SEQUENTIAL.decision(conn,str(row.get('customer_id') or ''),
            str(row.get('contact_id') or ''),current_email_id=str(row.get('id') or ''))
        return [] if verdict['allowed'] else [
            '替代联系人顺序发送门禁未通过：'+verdict['reason']]
    if not version.startswith('lanjing-parallel-person-'):
        return []
    customer_id = str(row.get('customer_id') or '')
    prior = conn.execute("""SELECT id FROM email_outbox WHERE customer_id=? AND id<>?
        AND (status IN ('sent','sent_archive_failed') OR sent_at IS NOT NULL
             OR smtp_message_id IS NOT NULL)
        ORDER BY id LIMIT 1""", (customer_id, str(row.get('id') or ''))).fetchone()
    if prior:
        return [f"同一公司已有发信记录 {prior['id']}；独立联系人并行首封已停用，禁止发送此旧排程"]
    return ["独立联系人并行首封通道已停用；需重新走公司级唯一联系人审批流程"]


def pre_send_errors(conn, row: Mapping[str, Any], action: str) -> list[str]:
    """Re-check business guards immediately before CRM hands work to Email MCP."""
    errors: list[str] = []
    import sales_recipient_policy as SALES_ROUTE
    errors.extend(SALES_ROUTE.errors(conn,row))
    errors.extend(mandatory_ai_source_errors(row, conn))
    # Human-selected To/CC bypasses contact-directory verification, not
    # technical DNS/MX proof. Recheck before actual dispatch if cache is stale.
    if LBC.PUBLIC_BRAND == "lanjing":
        import manual_email_recipient_preflight as MANUAL_RECIP
        errors.extend(MANUAL_RECIP.before_send(conn,dict(row)))
    errors.extend(task_purpose_errors(conn,row))
    errors.extend(company_parallel_first_touch_errors(conn,row))
    # Final gate for account-bound drafts; never infer sender from server env.
    import multi_sales_email_policy as MULTI_EMAIL
    errors.extend(MULTI_EMAIL.approval_identity_errors(conn, dict(row)))
    if LBC.PUBLIC_BRAND == "lanjing":
        import lanjing_initial_outreach_service as LJ_INITIAL
        errors.extend(LJ_INITIAL.approval_errors(
            conn, row, enforce_history_available=True))
    if row.get("status") != "approved":
        errors.append(f"邮件状态必须是 approved（当前 {row.get('status') or 'unknown'}）")
    if not approval_valid(row):
        errors.append("approval/content_hash 已失效，请重新批准当前版本")
    if (LBC.PUBLIC_BRAND == "lanjing"
            and not (MULTI_EMAIL.multi_mode_enabled() and row.get("mailbox_account_id"))
            and not signature_payload_consistent(row, conn)):
        errors.append("邮件纯文本/HTML签名与当前CRM默认签名不一致；请重新保存草稿并预览后再批准")
    errors.extend(outbound_closing_errors(row,conn=conn))
    if has_unresolved_quote_price(row.get("body_text"), row.get("body_html")):
        errors.append("报价中存在未填写价格占位符，请补齐价格并重新批准后再发送")
    import commercial_request_coverage_service as COMMERCIAL_COVERAGE
    errors.extend(COMMERCIAL_COVERAGE.approval_errors(conn,row))
    import ai_reply_clarification_service as AIQ
    errors.extend(AIQ.approval_errors(conn,row))
    if LBC.PUBLIC_BRAND == "lanjing":
        # Only inspect newly authored content, not old quoted messages in replies.
        new_text = str(row.get("body_text") or "").split(
            "------------------ Original Message ------------------", 1
        )[0]
        new_html = str(row.get("body_html") or "").split("<blockquote", 1)[0]
        authored = (new_text + "\n" + new_html).lower()
        from lanjing_personal_continuity import permitted_transition_wording
        legacy_terms=bool(re.search(r"\b(?:luokechem\.com|qingdao\s+luoke\s+chemical)\b", authored)
                          or "洛可化工" in authored)
        authorized_transition=(legacy_terms
             and (LJ_INITIAL.verified_personal_transition(conn,row)
                  or LJ_INITIAL.alex_factual_transition_permitted(row, authored))
             and permitted_transition_wording(authored))
        if legacy_terms and not authorized_transition:
            errors.append(
                "邮件仍包含洛可旧品牌/邮箱；请生成澜晶签名及正文后重新审核批准"
            )
        cc = str(row.get("cc") or "").lower()
        if "@luokechem.com" in cc:
            errors.append(
                "旧洛可域名仍在抄送人中；需人工确认并更新后才能用澜晶邮箱发信"
            )
    sibling = successful_sibling_dispatch(conn, row)
    if sibling:
        errors.append(
            f"关联待办 {row.get('task_id')} 已由另一邮件 {sibling['id']} 成功发送；"
            "禁止同一待办再次发送，避免重复触达"
        )

    customer = conn.execute(
        "SELECT * FROM customers WHERE id=?", (row.get("customer_id"),)
    ).fetchone()
    customer = dict(customer) if customer else None
    if not customer:
        errors.append("关联客户不存在")
    else:
        import email_country_policy_exception as COUNTRY_EXCEPTION
        permitted_country_only=(
            customer.get("excluded")
            and customer.get("exclude_reason")==COUNTRY_EXCEPTION.EXCLUDED_COUNTRY_REASON
            and (COUNTRY_EXCEPTION.eligibility(customer) if LBC.PUBLIC_BRAND=="lanjing"
                 else COUNTRY_EXCEPTION.valid(conn,row,customer))
        )
        import manual_owner_intake_exclusion as OWNER_INTAKE
        # Pending CRM intake research only forbids autonomous outreach.
        # The authenticated owner may compose a reviewable draft without
        # changing customer exclusion or bypassing real opt-outs.
        permitted_owner_intake=(
            LBC.PUBLIC_BRAND=="lanjing"
            and OWNER_INTAKE.permitted(conn,dict(row),customer))
        if customer.get("excluded") and not (
                permitted_country_only or permitted_owner_intake):
            errors.append("客户已被排除，禁止发送")
        if customer.get("merged_into"):
            errors.append(f"客户已合并到 {customer.get('merged_into')}，禁止从旧主体发送")
        if customer.get("status") in _STOPPED_CUSTOMER_STATUSES:
            errors.append(f"客户状态为 {customer.get('status')}，禁止发送")

    if row.get("task_id"):
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
        if not task:
            errors.append("关联待办不存在")
        elif task["status"] != "open":
            errors.append(f"关联待办已不是 open（当前 {task['status']}），需要重新确认")
        elif (str(task["task_type"] or "") == "lanjing_development_followup"
              or (str(task["task_type"] or "") in ("no_reply_followup","low_frequency_review")
                  and str(task["note"] or "").startswith(
                      "【系统节奏任务 customer-cadence-v2】"))):
            # A draft may be approved early, but never dispatched ahead of the
            # customer-business-day cadence. This is a dispatch-time safety gate.
            import cadence_policy_owner_service as CADENCE_OWNER
            task_dict = dict(task)
            if CADENCE_OWNER.is_machine_cadence(task_dict):
                policy_owner = CADENCE_OWNER.decision(conn, task_dict["customer_id"])
                if policy_owner.get("owner") != CADENCE_OWNER.task_owner(
                    task_dict["task_type"]
                ):
                    errors.append(
                        "无回复跟进策略归属已变化，关联任务不再是生效节奏；"
                        "停止自动发送并人工核查（不可重复发送）"
                    )

            due = str(task["due_date"] or "")[:16]
            send_at = str(row.get("send_at_beijing") or "")[:16]
            if due and send_at and send_at < due:
                errors.append(
                    f"跟进尚未到客户工作日节点（最早 {due} 北京时间）；"
                    "请重新安排发送时间并重新审批"
                )
            if action in ("send_now","send_now_expired") and due and now_str()[:16] < due:
                errors.append(f"跟进还未到客户工作日节点（最早 {due} 北京时间），禁止立即发送")


    if row.get("contact_id"):
        contact = conn.execute("SELECT * FROM contacts WHERE id=?", (row["contact_id"],)).fetchone()
        if not contact:
            errors.append("关联联系人不存在")
        else:
            contact = dict(contact)
            if contact.get("is_do_not_send"):
                errors.append("关联联系人已标记禁止发送")
            if contact.get("verify_result") in _BAD_VERIFY_RESULTS:
                errors.append(f"关联联系人邮箱核验结果为 {contact.get('verify_result')}，禁止发送")
            if str(contact.get("email_status") or "").strip().lower() in {"bounce", "delivery_issue"}:
                errors.append(f"关联联系人邮箱存在退信/投递异常（{contact.get('email_status')}），禁止发送")

    to_pairs = getaddresses([row.get("to_addr") or ""])
    to_addrs = [(addr or "").strip().lower() for _, addr in to_pairs if (addr or "").strip()]
    if not to_addrs:
        errors.append("缺少有效 To 地址")

    import email_bounce_service as EBS
    for addr in recipient_addresses(row):
        if "@" not in addr or addr.startswith("@") or addr.endswith("@"):
            errors.append(f"邮箱地址格式异常: {addr}")
            continue
        _, domain = EC.split_addr(addr)
        if EC.is_placeholder_domain(domain):
            errors.append(f"地址 {addr} 使用保留示例/占位域，禁止发送")
            continue
        if not is_internal_address(addr):
            contacts = conn.execute(
                "SELECT is_do_not_send,verify_result,email_status FROM contacts WHERE lower(email)=?", (addr,)
            ).fetchall()
            for c in contacts:
                if c["is_do_not_send"]:
                    errors.append(f"地址 {addr} 已标记禁止发送")
                    break
                if c["verify_result"] in _BAD_VERIFY_RESULTS:
                    errors.append(f"地址 {addr} 核验结果为 {c['verify_result']}，禁止发送")
                    break
                if str(c["email_status"] or "").strip().lower() in {"bounce", "delivery_issue"}:
                    errors.append(f"地址 {addr} 存在退信/投递异常（{c['email_status']}），禁止发送")
                    break
        bounced = conn.execute(
            "SELECT 1 FROM events WHERE lower(bounce_addr)=? LIMIT 1", (addr,)
        ).fetchone()
        if bounced or EBS.has_blocking_bounce(conn, addr):
            errors.append(f"地址 {addr} 有历史退信记录，禁止发送")

    # Permanent Lanjing development SOP, not a cohort-specific AQ-04 exception:
    # new-thread prospecting and bounced-contact recovery must be customer-local.
    if LBC.PUBLIC_BRAND == "lanjing":
        import email_local_hours_policy as LOCAL_HOURS
        errors.extend(LOCAL_HOURS.plan_errors(conn,row,action))

    if action == "send_now" and row.get("send_at_beijing"):
        errors.append("当前版本绑定了计划发送时间；请使用定时发送，或在计划时间过期后选择“立即发送”")
    if action == "schedule" and not row.get("send_at_beijing"):
        errors.append("定时发送必须先填写计划发送时间并重新批准")

    # Phase 9 generated drafts get one more live guard immediately before dispatch.
    # Import lazily to avoid circular import: followup service itself uses EOS for content_hash.
    try:
        import email_followup_service as EFS
        errors.extend(EFS.pre_send_followup_errors(
            conn, str(row.get("id") or ""), action=action,
        ))
    except Exception as e:
        errors.append(f"半自动跟进发送前复核异常，已阻止发送: {e}")

    errors.extend(EAS.validation_errors(row, conn=conn))
    try:
        resolve_attachments(row)
    except FileNotFoundError as e:
        errors.append(str(e))
    return list(dict.fromkeys(errors))


def mcp_payload(row: Mapping[str, Any], *, include_schedule_time: bool = False,
                conn=None) -> dict[str, Any]:
    # Last synchronous boundary before any Email MCP transport call. Never
    # silently add a salutation here: that would change the user-approved
    # bytes, invalidate the approval hash, and make preview != actual mail.
    # Account-bound 4193 mail MUST validate its persisted personal signature
    # against the same formally opened CRM connection used at approval.
    # The former call omitted conn, always blocking correctly signed Alex
    # messages and leaking an uncaught ValueError as HTTP 500 on scheduling.
    # Legacy unbound drafts continue using their existing global signature.
    if row.get("mailbox_account_id") and conn is None:
        # A personal signature cannot be validated from stale process-global
        # constants, even when the process brand config is stale or missing.
        raise ValueError("CRM SMTP payload blocked: 缺少本人邮箱签名核验数据库连接")
    closing_errors = outbound_closing_errors(row, conn=conn)
    if closing_errors:
        raise ValueError("CRM SMTP payload blocked: " + "；".join(closing_errors))
    payload: dict[str, Any] = {
        "external_id": str(row.get("id") or ""),
        # Bind the Email MCP durable record to this exact CRM-approved version.
        "request_hash": str(row.get("content_hash") or compute_content_hash(row)),
        "to": row.get("to_addr") or "",
        "cc": row.get("cc") or "",
        "subject": row.get("subject") or "",
        "body": row.get("body_text") or "",
        "html": row.get("body_html") or "",
        "attachments": resolve_attachments(row),
        "approved": True,
        # Never allow a CRM-branded message to leave via a different SMTP user.
        "expected_sender": LBC.COMPANY["sender_email"],
        "in_reply_to": row.get("in_reply_to") or "",
        "references": _attachments(row.get("references_json") or "[]"),
    }
    if include_schedule_time:
        payload["send_at_beijing"] = row.get("send_at_beijing") or ""
    return payload


def backfill_content_hashes(conn) -> int:
    """Persist missing/stale current hashes and fail closed on stale approvals.

    This is intentionally idempotent and safe to run at every startup/migration.
    It never grants approval.  If an allegedly approved record no longer matches
    its approved hash, it is moved back to awaiting_approval.
    """
    changed = 0
    rows = conn.execute("SELECT * FROM email_outbox").fetchall()
    for raw in rows:
        row = dict(raw)
        current = compute_content_hash(row)
        updates: dict[str, Any] = {}
        if row.get("content_hash") != current:
            updates["content_hash"] = current
        # Approval invalidation is meaningful only before dispatch. Sent/terminal history
        # must never re-enter the human approval queue because of hash backfill.
        pre_send_statuses = {"draft", "awaiting_approval", "approved", "scheduled"}
        if (
            row.get("status") in pre_send_statuses
            and row.get("approval_status") == "approved"
            and row.get("approved_content_hash") != current
        ):
            updates["approval_status"] = "awaiting_approval"
            if row.get("status") == "approved":
                updates["status"] = "awaiting_approval"
        if updates:
            sets = ", ".join(f"{k}=?" for k in updates)
            conn.execute(
                f"UPDATE email_outbox SET {sets} WHERE id=?",
                list(updates.values()) + [row["id"]],
            )
            changed += 1
    return changed
