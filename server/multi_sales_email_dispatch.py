"""M6-02 outbound routing by immutable email_outbox mailbox.

Do not infer mailbox from current browser/worker/session, or retry using a
different SMTP profile. Legacy Alex records retain the existing adapter only
while the single-user feature mode remains active.
"""
from __future__ import annotations

from urllib.parse import quote
import os
import httpx

import email_mcp_client as EMC
import multi_sales_email_policy as POLICY
import multi_sales_mailbox as MAIL
import multi_sales_identity as ID
import multi_sales_step4_transport as STEP4


def _row(row):
    return dict(row)


def _transport(conn, row):
    data = _row(row)
    account_id = data.get("mailbox_account_id")
    owner = data.get("sales_owner_user_id")
    if not account_id or not owner:
        raise EMC.EmailMCPError("邮件尚未绑定不可变的销售负责人和发件邮箱")
    if data.get("transport_job_account_id") not in (None, account_id):
        raise EMC.EmailMCPError("排程记录原始账号与当前发件账号不一致，禁止切换队列")
    return MAIL.EmailAccountTransport(), owner, account_id


def _legacy_allowed(conn, row, *, outbound: bool):
    data = _row(row)
    # There is no 'default Alex' transport after the exclusive 4193
    # cutover. Refuse even read-only job lookups through the old bridge.
    if POLICY.legacy_alex_retired():
        raise EMC.EmailMCPError(
            "4192 旧发件通道已停用；此邮件未绑定员工邮箱，请重新绑定并审批，禁止发送")
    if data.get("mailbox_account_id"):
        raise EMC.EmailMCPError("账户绑定邮件不允许使用 Alex 兼容桥接")
    if data.get("sales_owner_user_id") not in (None, ID.ALEX_ID):
        raise EMC.EmailMCPError("非 Alex 邮件缺少邮箱账号绑定，禁止回退 Alex")
    if outbound and POLICY.multi_mode_enabled():
        raise EMC.EmailMCPError("多人模式禁止不含发件账号的旧单人外发")
    if outbound:
        # Legacy rows may have NULL sales_owner_user_id. In a shared DB the
        # actual customer owner must still be Alex at the dispatch boundary.
        customer_id=data.get("customer_id")
        owner=conn.execute("SELECT owner_user_id FROM customers WHERE id=?",
                           (customer_id,)).fetchone() if customer_id else None
        if not owner or owner[0]!=ID.ALEX_ID:
            raise EMC.EmailMCPError(
                "客户不归属 Alex，旧单用户邮箱不可发送；需负责人独立邮件通道")
    return data


def job(conn, row, reference: str):
    data = _row(row)
    if data.get("mailbox_account_id"):
        # Following the single-writer 4193 cutover, unsigned /email/jobs/...
        # is intentionally disabled. A read-only job probe must use the
        # original owner's signed, account-scoped receipt, even for a draft
        # which was never approved. Signed not_found is the ONLY evidence
        # permitting local draft-time refresh; errors always fail closed.
        owner = data.get("sales_owner_user_id")
        if owner and STEP4.selected(conn, owner, data["id"]):
            if reference != data["id"]:
                raise EMC.EmailMCPError(
                    "Durable receipt requires the immutable CRM email ID")
            try:
                receipt = STEP4.receipt(conn, owner, reference)
            except (STEP4.Step4TransportDenied, httpx.HTTPError,
                    OSError) as exc:
                raise EMC.EmailMCPError(
                    "Signed 4193 durable task receipt unavailable") from exc
            if not receipt.get("ok"):
                raise EMC.EmailMCPError("Unsigned or unverifiable task status")
            if not receipt.get("found") and receipt.get("status") == "not_found":
                return {"ok":False,"status":"not_found",
                        "safe_to_auto_retry":False}
            if receipt.get("found") and isinstance(receipt.get("job"),dict):
                return receipt["job"]
            raise EMC.EmailMCPError("Ambiguous signed 4193 task receipt")
        try:
            transport, owner, account = _transport(conn, data)
            return transport.request(
                conn, owner, account, "GET",
                "/email/jobs/" + quote(str(reference), safe=""),
                allow_statuses={"failed", "not_found", "cancelled"},
            )
        except MAIL.MailboxIdentityError as exc:
            raise EMC.EmailMCPError(str(exc)) from exc
    _legacy_allowed(conn, data, outbound=False)
    return EMC.job(reference)


def job_by_email_id(email_id: str):
    """Safe read-first lookup for recovery routes without an open DB cursor."""
    from db import get_conn
    conn = get_conn()
    try:
        raw = conn.execute(
            "SELECT * FROM email_outbox WHERE id=?", (email_id,),
        ).fetchone()
        if not raw:
            raise EMC.EmailMCPError("Email record not found")
        return job(conn, raw, email_id)
    finally:
        conn.close()


def health(conn, row):
    data = _row(row)
    if data.get("mailbox_account_id"):
        # An actual job query must validate both selected endpoint and true
        # bridge identity; a generic global Alex health probe is insufficient.
        return job(conn, data, data["id"])
    _legacy_allowed(conn, data, outbound=False)
    return EMC.health()


def dispatch(conn, row, payload, *, mode: str, employee_actor: str | None = None):
    data = _row(row)
    if mode not in {"send", "schedule"}:
        raise EMC.EmailMCPError("Unknown email delivery mode")
    if data.get("mailbox_account_id"):
        # The existing Alex worker/router has NO authenticated employee
        # principal and therefore can never claim an Iris mail. A new caller
        # must carry the verified user's ID explicitly AND be commissioned.
        # Do this BEFORE the source row changes to `sending`, not merely in
        # an SMTP adapter that runs after an old worker has claimed the row.
        if (os.environ.get("CRM_PERSONAL_DISPATCH_ENABLED")!="1" or
                not employee_actor or employee_actor!=data.get("sales_owner_user_id")):
            raise EMC.EmailMCPError(
                "个人邮箱邮件未取得本人签名授权，旧版 Alex Worker 不得代发或排程")
        if (data.get("approval_status")!="approved" or
                data.get("approved_by_user_id")!=employee_actor or
                not data.get("approved_at") or
                not data.get("approved_content_hash") or
                data.get("approved_content_hash")!=data.get("content_hash")):
            raise EMC.EmailMCPError("本人邮箱缺少当前签名批准的不可变正文版本")
        errors = POLICY.approval_identity_errors(conn, data)
        if errors:
            raise EMC.EmailMCPError("；".join(errors))
        if not payload.get("external_id") or payload["external_id"] != data["id"]:
            raise EMC.EmailMCPError("Email MCP external_id 不等于邮件编号，禁止发送")
        if payload.get("request_hash") != data.get("content_hash"):
            raise EMC.EmailMCPError("发件请求 hash 未绑定人工审批版本")
        try:
            transport, owner, account = _transport(conn, data)
            # Old company-level payload builder still emits Alex as an SMTP
            # hint. It is NOT an authorized sender for a bound employee row.
            # Transport verifies the account registry and overwrites sender
            # with that bridge-proven mailbox; approved identity hash includes it.
            routed_payload = dict(payload)
            routed_payload.pop("expected_sender", None)
            return transport.request(
                conn, owner, account, "POST",
                "/email/send" if mode == "send" else "/email/schedule", routed_payload,
                allow_statuses={"failed", "idempotency_conflict"},
            )
        except MAIL.MailboxIdentityError as exc:
            raise EMC.EmailMCPError(str(exc)) from exc
    _legacy_allowed(conn, data, outbound=True)
    return EMC.send_now(payload) if mode == "send" else EMC.schedule(payload)


def history_search(conn, row, *, folder="Sent", criterion="ALL", limit=50, receipt_nonce=None):
    """Read sending evidence in the same mailbox that originally held the job."""
    data = _row(row)
    if data.get("mailbox_account_id"):
        try:
            transport, owner, account = _transport(conn, data)
            return transport.request(
                conn, owner, account, "POST", "/imap/history-search",
                {"folder": folder, "criterion": criterion, "limit": limit, **({"receipt_nonce":receipt_nonce} if receipt_nonce else {})},
            )
        except MAIL.MailboxIdentityError as exc:
            raise EMC.EmailMCPError(str(exc)) from exc
    _legacy_allowed(conn, data, outbound=False)
    return EMC.history_search(folder=folder, criterion=criterion, limit=limit)


def cancel(conn, row, message_id: str):
    data = _row(row)
    if not message_id:
        raise EMC.EmailMCPError("缺少旧 MCP 消息 ID，禁止取消未知任务")
    if data.get("mailbox_account_id"):
        try:
            transport, owner, account = _transport(conn, data)
            return transport.request(
                conn, owner, account, "POST", "/email/cancel",
                {"msgid": message_id},
            )
        except MAIL.MailboxIdentityError as exc:
            raise EMC.EmailMCPError(str(exc)) from exc
    _legacy_allowed(conn, data, outbound=False)
    return EMC.cancel(message_id)
