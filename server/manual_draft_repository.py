"""Owner-bound manual draft persistence, no approval or transport authority."""
from fastapi import HTTPException
from database_access import Statement
from mailbox_identity_repository import IdentityRepository
import multi_sales_mailbox as MAIL
import services as AUDIT_SERVICE
from crm_business_repository import BusinessRepository
from approval_draft_persistence import _insert_statement
from db import IdGen
import multi_sales_formal_business as BUSINESS

CUSTOMER=Statement("SELECT excluded,merged_into FROM customers WHERE id=:cid",
 "SELECT excluded,merged_into FROM customers WHERE id=%(cid)s",("cid",))
CONTACT=Statement("SELECT email,is_do_not_send FROM contacts WHERE id=:contact AND customer_id=:cid",
 "SELECT email,is_do_not_send FROM contacts WHERE id=%(contact)s AND customer_id=%(cid)s",("contact","cid"))
TASK=Statement("""SELECT assigned_user_id,status,is_send,worker_state,outbound_account_id FROM tasks WHERE id=:task AND customer_id=:cid""",
 """SELECT assigned_user_id,status,is_send,worker_state,outbound_account_id FROM tasks WHERE id=%(task)s AND customer_id=%(cid)s""",("task","cid"))
BUSY=Statement("""SELECT 1 FROM email_outbox WHERE customer_id=:cid AND contact_id=:contact
 AND status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','delivery_unconfirmed') LIMIT 1""",
 "SELECT 1 WHERE manual_contact_busy(%(cid)s,%(contact)s)",("cid","contact"))
OWNER_TEST_BUSY=Statement("""SELECT 1 FROM email_outbox WHERE customer_id=:cid AND contact_id=:contact
 AND status IN ('draft','awaiting_approval','approved','scheduled','sending') AND review_held_at IS NULL LIMIT 1""",
 "",("cid","contact"))
FIELDS=tuple("""id customer_id contact_id task_id to_addr cc subject body_text body_html attachments_json references_json send_at_beijing status approval_status content_hash created_at updated_at sales_owner_user_id created_by_user_id mailbox_account_id sender_identity_hash signature_snapshot_hash ai_metadata_json""".split())
INSERT=_insert_statement("email_outbox",FIELDS)
AUDIT=Statement("""INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at,evidence_json)
 VALUES('email_outbox',:eid,'created',NULL,'awaiting_approval','web',:reason,:stamp,:evidence)""",
 """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at,evidence_json)
 VALUES('email_outbox',%(eid)s,'created',NULL,'awaiting_approval','web',%(reason)s,%(stamp)s,%(evidence)s)""",
 ("eid","reason","stamp","evidence"))

class ManualDraftRepository(IdentityRepository):
    @property
    def _p3_rehearsal(self):
        return self.dialect=="postgresql" and not getattr(self.conn,"_is_pg_compat",False)
    def lock_actor(self,uid):
        if not self._p3_rehearsal:return
        if self.conn.execute("SELECT session_user::text").fetchone()[0]!=uid:
            raise HTTPException(403,"Employee identity does not match authenticated database login")
        if self.conn.execute("SHOW transaction_isolation").fetchone()[0]!="read committed":
            raise RuntimeError("Manual draft requires READ COMMITTED")
        # Fixture lock domain covers identity, occupancy and handoff writers.
        self.conn.execute("SELECT lock_manual_draft_runtime()")
        BusinessRepository(self.conn,dialect="postgresql").actor(uid,write=True)
    def start(self,uid,cid):
        if not self._p3_rehearsal:BUSINESS._active_owner(self.conn,uid,cid)
        else:
            self.lock_actor(uid)
            owner=self.owner(cid)
            if not owner:raise HTTPException(404,"客户不存在")
            if owner[0]!=uid:raise HTTPException(403,"此客户归属其他员工；可查看但不可修改")
    def customer(self,cid):return self.execute(CUSTOMER,cid=cid).fetchone()
    def contact(self,cid,contact):return self.execute(CONTACT,cid=cid,contact=contact).fetchone()
    def task(self,cid,task):return self.execute(TASK,cid=cid,task=task).fetchone()
    def busy(self,cid,contact,owner_test):
        if owner_test and self._p3_rehearsal:raise RuntimeError("Owner-test exception not ported")
        if not self._p3_rehearsal:
            sql=(OWNER_TEST_BUSY if owner_test else BUSY).sqlite
            return self.conn.execute(sql.replace(":cid","?").replace(":contact","?"),(cid,contact)).fetchone()
        return self.execute(OWNER_TEST_BUSY if owner_test else BUSY,cid=cid,contact=contact).fetchone()
    def next_id(self):
        if not self._p3_rehearsal:return IdGen(self.conn,"email_outbox","EML").next()
        from postgres_display_ids import next_display_id
        return next_display_id(self.conn,"email_outbox")
    def insert_draft(self,values):
        self.execute(INSERT,**values)
    def audit_draft(self,eid,reason,stamp,evidence):
        self.execute(AUDIT,eid=eid,reason=reason,stamp=stamp,evidence=evidence)

    def mine(self,uid,eid):
        from multi_sales_original_draft_m632 import _mine
        if not self._p3_rehearsal:return _mine(self.conn,uid,eid)
        self.lock_actor(uid)
        row=self.conn.execute("SELECT * FROM email_outbox WHERE id=%s",(eid,)).fetchone()
        if not row:raise HTTPException(404,"邮件不存在")
        data=dict(row)
        self.start(uid,data["customer_id"])
        if not data.get("mailbox_account_id") or data.get("sales_owner_user_id")!=uid:
            raise HTTPException(403,"邮件发件身份未冻结为当前员工本人邮箱")
        try:mailbox=MAIL.bound_employee_identity_mailbox(self.conn,uid,data["mailbox_account_id"],repository=self)
        except MAIL.MailboxIdentityError as exc:raise HTTPException(403,"当前员工没有此邮箱的独立访问权限") from exc
        return data,mailbox
    def has_handoff(self,eid):
        if not self._p3_rehearsal:
            from multi_sales_original_draft_m632 import _has_personal_handoff
            return _has_personal_handoff(self.conn,eid)
        return bool(self.conn.execute("SELECT manual_handoff_exists(%s)",(eid,)).fetchone()[0])
    def revoke(self,uid,eid,before,updates,reason):
        if not self._p3_rehearsal:
            self.conn.execute("UPDATE email_outbox SET "+",".join(k+"=?" for k in updates)+" WHERE id=?",[*updates.values(),eid])
            AUDIT_SERVICE.log_changes(self.conn,"email_outbox",eid,before,updates,reason=reason,actor=uid)
            return
        # Only a dedicated, owner-checked reversal function may mutate these
        # approval columns. No application UPDATE privilege is granted.
        changed=self.conn.execute("SELECT revoke_manual_approval(%s,%s,%s)",
            (eid,updates["updated_at"],reason)).fetchone()[0]
        if not changed:raise HTTPException(409,"邮件审批状态已被并发修改")
