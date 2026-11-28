"""Isolated native PG human approval transaction.

Only the private rehearsal pool and a trusted internal service actor may use
this entry. No HTTP endpoint, employee SQL login, handoff, SMTP, retry or
production database selector. All fixture evidence writers share a database
fence. Historical signature rebinding and tracking repair share the same explicit
human approval transaction and rollback boundary.
"""
from fastapi import HTTPException
from approval_evidence_repository import EvidenceRepository
from mailbox_identity_repository import IdentityRepository
from approval_draft_persistence import APPROVE,HOLD
import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_original_approval_m634 as REVIEW
import multi_sales_personal_writer_m651 as WRITER
import multi_sales_attachment_receipt_m643 as FILES
import lanjing_held_review_policy as HELD
import email_engagement_service as ENG
import multi_sales_legacy_approval_restore as LEGACY
from db import now_str

_FIELDS=("email_id","mailbox_account_id","sales_owner_user_id","approved_by_user_id",
         "approved_content_hash","approval_timestamp","manifest_json","manifest_hash")

class Registry(IdentityRepository):
    full_registry=True

class Store(EvidenceRepository):
    def __init__(self,conn):
        super().__init__(conn,dialect="postgresql",transactional=True)
        self.identity=Registry(conn,dialect="postgresql")

    def mine(self,uid,eid):
        row=self.outbox(eid)
        if not row or row["sales_owner_user_id"]!=uid or not row["mailbox_account_id"]:
            raise HTTPException(404,"本人邮件不存在")
        data=dict(row)
        user=self.identity.user(uid)
        owner=self.identity.owner(data["customer_id"])
        if not user or user[1] not in ("sales","admin") or user[2]!="active" or not owner or owner[0]!=uid:
            raise HTTPException(403,"邮件负责人已变化")
        try:
            MAIL.bound_employee_identity_mailbox(self.conn,uid,data.get("mailbox_account_id"),repository=self.identity)
        except MAIL.MailboxIdentityError as exc:
            raise HTTPException(403,"邮箱身份不可用") from exc
        return data

    def has_handoff(self,eid):
        return any(self.conn.execute("SELECT 1 FROM "+t+" WHERE email_id=%s",(eid,)).fetchone()
                   for t in ("personal_email_handoff_intents","personal_email_immediate_intents"))

    def receipt(self,eid):
        return self.conn.execute("SELECT * FROM personal_email_attachment_receipts WHERE email_id=%s",(eid,)).fetchone()
    def insert_receipt(self,values):
        return self.conn.execute("INSERT INTO personal_email_attachment_receipts("+",".join(_FIELDS)+") VALUES("+",".join(["%s"]*8)+") ON CONFLICT(email_id) DO NOTHING",values)
    def archive_receipt(self,values,stamp):
        self.conn.execute("INSERT INTO personal_email_attachment_receipt_history("+",".join(_FIELDS)+",archived_at) VALUES("+",".join(["%s"]*9)+") ON CONFLICT(email_id,approved_content_hash,approval_timestamp) DO NOTHING",(*values,stamp))
    def archived_receipt(self,eid,digest,stamp):
        return self.conn.execute("""SELECT mailbox_account_id,sales_owner_user_id,approved_by_user_id,manifest_json,manifest_hash
          FROM personal_email_attachment_receipt_history WHERE email_id=%s AND approved_content_hash=%s AND approval_timestamp=%s""",(eid,digest,stamp)).fetchone()
    def remove_receipt(self,eid):
        return self.conn.execute("DELETE FROM personal_email_attachment_receipts WHERE email_id=%s",(eid,)).rowcount

    def legacy_signature(self):
        return self.conn.execute("SELECT signature_text,signature_html,show_logo FROM email_signature_settings WHERE company_id='LANJING'").fetchone()
    def create_legacy_signature(self,account,payload,uid,stamp):
        return self.conn.execute("""INSERT INTO email_account_signatures
            (account_id,signature_text,signature_html,show_logo,version,updated_by_user_id,updated_at)
            VALUES(%s,%s,%s,%s,1,%s,%s) ON CONFLICT(account_id) DO NOTHING""",
            (account,payload["text"],payload["html"],payload["show_logo"],uid,stamp)).rowcount
    def bind_legacy_signature(self,row,uid,old,after,digest,stamp):
        return self.conn.execute("""UPDATE email_outbox SET sender_identity_hash=%s,signature_snapshot_hash=%s,
          content_hash=%s,updated_at=%s WHERE id=%s AND mailbox_account_id=%s AND sales_owner_user_id=%s
          AND content_hash=%s AND approval_status!='approved'
          AND sender_identity_hash IS NULL AND signature_snapshot_hash IS NULL
          AND approved_content_hash IS NULL AND approved_at IS NULL AND scheduled_at IS NULL
          AND email_mcp_msgid IS NULL AND smtp_message_id IS NULL AND sent_at IS NULL""",
          (after["sender_identity_hash"],after["signature_snapshot_hash"],digest,stamp,row["id"],
           row["mailbox_account_id"],uid,old)).rowcount
    def rebind_tracking(self,row,old,new,uid):
        if self.conn.execute("""UPDATE email_engagement_manifests SET rendered_hash=%s
          WHERE email_id=%s AND rendered_hash=%s AND enabled=1 AND revoked_at_utc IS NULL
          AND customer_id=%s AND contact_id=%s AND sender_user_id=%s""",
          (new,row["id"],old,row["customer_id"],row["contact_id"],row["sales_owner_user_id"])).rowcount!=1:
            raise ENG.EngagementError("Tracking schedule snapshot changed concurrently")
        self.audit(row["id"],"rendered_hash",old,new,uid,"仅更新发送时间；追踪 HTML/Token 未变，仍需本人重新审批",now_str(),entity="email_engagement_manifests")

    def audit(self,eid,field,old,new,uid,reason,stamp,*,entity="email_outbox"):
        self.conn.execute("""INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",(entity,eid,field,old,new,uid,reason,stamp))


def approve(pool,uid,eid,payload,*,knowledge,health_reader):
    """Trusted authenticated actor, not a client-supplied approved_by field."""
    WRITER._gate()
    WRITER._hash(payload.expected_content_hash)
    if payload.approved_by not in (None,uid):
        raise HTTPException(409,"不能代其他员工审批")
    with pool.transaction() as conn:
        store=Store(conn)
        row=store.mine(uid,eid)
        if store.has_handoff(eid) or row["status"] not in ("draft","awaiting_approval") or row.get("approval_status")=="approved" or any(row.get(k) for k in (
            "approved_at","approved_content_hash","review_held_at","sent_at","email_mcp_msgid","smtp_message_id","crm_event_id","scheduled_at","transport_job_account_id")):
            raise HTTPException(409,"邮件不在首次本人审批状态")
        digest=EOS.compute_content_hash(row)
        if row.get("content_hash")!=digest or payload.expected_content_hash!=digest:
            raise HTTPException(409,"邮件已变化，请刷新预览")
        try:
            rebound=LEGACY.bind_in_approval(conn,uid,row,digest,repository=store,health_reader=health_reader)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        if rebound:
            row=rebound;digest=EOS.compute_content_hash(row)
        ENG.repair_verified_schedule_edit(conn,row,uid,repository=store)
        checks=REVIEW.inspect_row(conn,uid,row,digest,repository=store,
            identity_repository=store.identity,knowledge=knowledge,health_reader=health_reader)
        if not checks["business_checks_passed"] or checks["blocking_reasons"] or not checks["approval_enabled"]:
            raise HTTPException(409,"；".join(checks["blocking_reasons"][:8]) or "本人审批尚未开放")
        stamp=now_str()
        sql,args=APPROVE.bind(dict(stamp=stamp,uid=uid,digest=digest,eid=eid,account=row["mailbox_account_id"]),dialect="postgresql")
        if conn.execute(sql,args).rowcount!=1:
            raise HTTPException(409,"邮件审批状态已被并发修改")
        current=store.mine(uid,eid)
        archived=FILES.archive_superseded_receipt(conn,current,uid,repository=store)
        receipt=None
        if FILES._attachments(current):
            receipt=FILES.freeze_after_human_approval(conn,current,uid,repository=store)
            FILES.verify_at_dispatch(conn,current,repository=store)
        return {"ok":True,"email_id":eid,"approved_content_hash":digest,
                "attachment_receipt":receipt,"previous_attachment_receipt_archived":archived,
                "remote_queued":False,"email_sent":False}


def change_review_hold(pool,uid,eid,*,held):
    with pool.transaction() as conn:
        store=Store(conn)
        row=store.mine(uid,eid)
        if row["status"] not in ("draft","awaiting_approval") or row.get("approval_status")=="approved" or store.has_handoff(eid):
            raise HTTPException(409,"只有本人未批准的待审核邮件可以挂起或恢复")
        old=row.get("review_held_at")
        if bool(old)==held:
            return {"ok":True,"changed":0,"item":row}
        if not held and not HELD.manual_resume_allowed(conn,eid,repository=store):
            raise HTTPException(409,"业务安全挂起不能直接恢复旧稿")
        stamp=now_str()
        new=stamp if held else None
        sql,args=HOLD.bind(dict(new=new,stamp=stamp,id=eid,uid=uid,held=int(held)),dialect="postgresql")
        if conn.execute(sql,args).rowcount!=1:raise HTTPException(409,"邮件状态已改变")
        if not held:
            conn.execute("""UPDATE lanjing_generic_draft_reviews SET state='released',reason='human_manual_resume',updated_at=%s
              WHERE email_id=%s AND held_at=%s AND state='research' AND reason='bounded_contact_research'""",(stamp,eid,old))
        store.audit(eid,"review_held_at",old,new,uid,"本人挂起待审；不批准、不排程、不发送" if held else "本人恢复待审；需要重新审批",stamp)
        return {"ok":True,"changed":1,"item":store.mine(uid,eid)}
