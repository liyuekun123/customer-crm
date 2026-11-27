"""Explicit owner re-approval path for a newly stranded 4192-era draft.

Only a still-unsent and unqueued, unbound draft with EXACT existing personal
signature may be re-frozen to 4193. No automatic migration or approval.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, Field

import email_outbox_service as EOS
import multi_sales_email_policy as POLICY
import multi_sales_mailbox as MAIL
import multi_sales_formal_business as BUSINESS
import multi_sales_step5_writer_stop as STOP
import services as AUDIT
from db import now_str


class RebindIn(BaseModel):
    expected_content_hash: str = Field(pattern=r'^[a-f0-9]{64}$')
    confirmed_by_owner: bool


def rebind(database:Path,uid:str,email_id:str,payload:RebindIn):
    if not payload.confirmed_by_owner:
        raise HTTPException(409,'请本人确认重新绑定发件邮箱；原批准不可沿用')
    if not POLICY.legacy_alex_retired():
        raise HTTPException(409,'旧邮箱退役切换尚未完成，不可迁移此邮件')
    # Never operate on a live legacy queue or permit the retired launchd
    # writer to race a one-time unsigned->signed ownership transition.
    import os
    if os.environ.get('CRM_TEST_MODE')!='1' and not STOP.old_services_remain_disabled():
        raise HTTPException(503,'旧邮箱写入服务未完全关闭，禁止转换邮件')

    def work(conn):
        row=conn.execute('SELECT * FROM email_outbox WHERE id=?',(email_id,)).fetchone()
        if row is None:raise HTTPException(404,'邮件不存在')
        before=dict(row)
        BUSINESS._active_owner(conn,uid,before['customer_id'])
        if (before['status'] not in ('approved','awaiting_approval','draft')
                or before.get('mailbox_account_id')
                or before.get('sales_owner_user_id') not in (None,uid)):
            raise HTTPException(409,'邮件不是可安全转换的未绑定旧审核稿')
        if any(before.get(key) for key in (
            'review_held_at','scheduled_at','sent_at','smtp_message_id',
            'email_mcp_msgid','crm_event_id','transport_job_account_id',
            'in_reply_to','reply_to_inbound_id','error')):
            raise HTTPException(409,'此邮件已有交接、线程或投递记录，必须保持原状态')
        try:refs=json.loads(before.get('references_json') or '[]')
        except (TypeError,ValueError):raise HTTPException(409,'邮件引用链格式异常')
        if refs:
            raise HTTPException(409,'旧线程需核实原始邮件，不可直接替换发件邮箱')
        actual=EOS.compute_content_hash(before)
        if (actual!=before.get('content_hash')
                or payload.expected_content_hash!=actual):
            raise HTTPException(409,'草稿版本已变更，拒绝旧页面转换')
        if before['status']=='approved' and (
                before.get('approval_status')!='approved'
                or before.get('approved_content_hash')!=actual):
            raise HTTPException(409,'旧批准摘要不一致，不能转换')
        if conn.execute("""SELECT 1 FROM personal_email_handoff_intents
             WHERE email_id=? LIMIT 1""",(email_id,)).fetchone():
            raise HTTPException(409,'已有本人邮箱交接记录，拒绝重新入队')
        try:
            mailbox=MAIL.bound_mailbox(conn,uid,for_send=True)
            account=MAIL.bound_employee_identity_mailbox(conn,uid,mailbox['id'])
            signature=MAIL.signature_snapshot(conn,account['id'])
        except MAIL.MailboxIdentityError as exc:
            raise HTTPException(409,'本人邮箱身份或签名未准备好') from exc
        # Only an exact existing signature can be transferred without
        # modifying the words the human already reviewed. Otherwise
        # require a brand-new manually reviewed draft.
        if (not signature['signature_text'].strip()
                or not signature['signature_html'].strip()
                or not (before.get('body_text') or '').rstrip().endswith(
                    signature['signature_text'].strip())
                or not (before.get('body_html') or '').rstrip().endswith(
                    signature['signature_html'].rstrip())):
            raise HTTPException(409,'旧草稿签名与本人邮箱不完全一致；请新建本人邮箱草稿')
        if not before.get('to_addr') or not before.get('subject'):
            raise HTTPException(409,'收件邮箱或标题缺失')
        candidate={**before,
            'mailbox_account_id':account['id'],
            'sales_owner_user_id':uid,
            'sender_identity_hash':MAIL.sender_snapshot_hash(account),
            'signature_snapshot_hash':signature['snapshot_hash']}
        new_digest=EOS.compute_content_hash(candidate)
        metadata=json.loads(before.get('ai_metadata_json') or '{}')
        if not isinstance(metadata,dict):raise HTTPException(409,'来源记录格式异常')
        metadata['retired_mailbox_rebinding']={
            'owner':uid,'account_id':account['id'],'old_content_hash':actual,
            'at':now_str(),'approval':'revoked; fresh owner approval required',
            'smtp_sent':False}
        now=now_str()
        cur=conn.execute("""UPDATE email_outbox SET
           sales_owner_user_id=?,mailbox_account_id=?,
           sender_identity_hash=?,signature_snapshot_hash=?,
           content_hash=?,approval_status='awaiting_approval',
           status='awaiting_approval',approved_content_hash=NULL,
           approved_at=NULL,approved_by=NULL,approved_by_user_id=NULL,
           ai_metadata_json=?,updated_at=?
           WHERE id=? AND content_hash=? AND mailbox_account_id IS NULL
             AND status IN ('approved','awaiting_approval','draft')
             AND email_mcp_msgid IS NULL AND smtp_message_id IS NULL
             AND sent_at IS NULL AND scheduled_at IS NULL""",(
            uid,account['id'],candidate['sender_identity_hash'],
            signature['snapshot_hash'],new_digest,
            json.dumps(metadata,ensure_ascii=False),now,email_id,actual))
        if cur.rowcount!=1:
            raise HTTPException(409,'邮件状态已变化，未执行重新绑定')
        AUDIT.log_change(conn,'email_outbox',email_id,
            'retired_mailbox_rebind',None,account['id'],
            reason='本人主动修正已退役4192草稿：原审批撤销；正文、收件人和时间保持不变；没有SMTP/入队操作',
            actor=uid)
        return {'ok':True,'id':email_id,'status':'awaiting_approval',
                'approval_status':'awaiting_approval',
                'content_hash':new_digest,'mailbox_account_id':account['id'],
                'old_approval_revoked':True,'manual_approval_required':True,
                'new_queue_created':False,'smtp_sent':False}
    return BUSINESS._tx(Path(database),work)
