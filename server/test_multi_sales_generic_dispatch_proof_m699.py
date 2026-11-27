"""M6-99: two fictional employee approvals, no actual mail or queue network."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_personal_handoff_m645 as HANDOFF_SCHEMA
import multi_sales_personal_writer_m651 as WRITER
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


class GenericEmployeeProofTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            "test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.c=fixture.conn
        self.iris_data,_=fixture.seed_approved()
        self.owner="usr_second_fake"
        self.mailbox="mail_second_fake"
        self.sender="sales2@lanjingchemical.com"
        self.endpoint="http://127.0.0.1:4200"
        self.c.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES(?,?,'Second Staff','sales','active')""",(self.owner,self.sender))
        self.c.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES(?,'LANJING','email',?,'verified',1)""",(self.mailbox,self.sender))
        self.c.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES(?,?,'owner',1,1)""",(self.owner,self.mailbox))
        self.c.execute("""INSERT INTO crm_user_preferences(
            user_id,default_email_account_id) VALUES(?,?)""",
            (self.owner,self.mailbox))
        self.c.execute("""INSERT INTO mailbox_transport_profiles(
            mailbox_account_id,status,transport_key)
            VALUES(?,'ready',?)""",(self.mailbox,self.endpoint))
        self.c.execute("""INSERT INTO email_account_signatures(
            account_id,signature_text,signature_html,show_logo,version)
            VALUES(?,'Second Staff Signature','<p>Second Staff Signature</p>',0,1)""",
            (self.mailbox,))
        self.c.execute("""INSERT INTO customers(id,name,owner_user_id)
            VALUES('CUS-SECOND','Synthetic Second Customer',?)""",(self.owner,))
        account=MAIL.bound_mailbox(self.c,self.owner,self.mailbox,for_send=True)
        signature=MAIL.signature_snapshot(self.c,self.mailbox)
        self.data={"id":"EML-SECOND","customer_id":"CUS-SECOND",
            "mailbox_account_id":self.mailbox,"sales_owner_user_id":self.owner,
            "to_addr":"buyer2@example.test","subject":"Second synthetic inquiry",
            "body_text":"Hello second buyer\nSecond Staff Signature",
            "body_html":"<p>Hello second buyer</p><p>Second Staff Signature</p>",
            "attachments_json":"[]","references_json":"[]",
            "status":"approved","approval_status":"approved",
            "approved_by_user_id":self.owner,"approved_at":"2035-11-14 08:00:00",
            "send_at_beijing":"2035-11-15 09:00:00",
            "sender_identity_hash":MAIL.sender_snapshot_hash(account),
            "signature_snapshot_hash":signature["snapshot_hash"]}
        self.data["content_hash"]=EOS.compute_content_hash(self.data)
        self.data["approved_content_hash"]=self.data["content_hash"]
        keys=list(self.data)
        self.c.execute("INSERT INTO email_outbox("+",".join(keys)+") VALUES("+
                       ",".join("?" for _ in keys)+")",tuple(self.data.values()))
        self.c.execute(HANDOFF_SCHEMA.SCHEMA)
        self.c.commit()
        self.request=EOS.mcp_payload(self.data,include_schedule_time=True,conn=self.c)
        self.request["expected_sender"]=self.sender

    def test_real_approval_proof_accepts_two_employee_identities_same_policy(self):
        checked=PROOF.verify(self.c,self.request,mode="schedule",
            worker_sender=self.sender,worker_endpoint=self.endpoint)
        self.assertEqual(checked["sender"],self.sender)
        self.assertEqual(checked["mailbox_account_id"],self.mailbox)
        self.assertEqual(checked["worker_endpoint"],self.endpoint)
        iris=EOS.mcp_payload(self.iris_data,include_schedule_time=False,conn=self.c)
        iris["expected_sender"]="iris@lanjingchemical.com"
        self.assertEqual(PROOF.verify(self.c,iris,mode="send",
            worker_sender="iris@lanjingchemical.com",
            worker_endpoint="http://127.0.0.1:4193")["sender"],
            "iris@lanjingchemical.com")

    def test_commercial_country_preference_is_advisory_but_other_exclusions_still_block(self):
        from lanjing_country_only_policy import EXCLUDED_COUNTRY_REASON
        self.c.execute("UPDATE customers SET country='俄罗斯',excluded=1,exclude_reason=? WHERE id='CUS-SECOND'",(EXCLUDED_COUNTRY_REASON,))
        self.c.commit()
        self.assertEqual(PROOF.verify(self.c,self.request,mode="schedule",worker_sender=self.sender,worker_endpoint=self.endpoint)["sender"],self.sender)
        self.c.execute("UPDATE customers SET exclude_reason='客户明确禁止联系' WHERE id='CUS-SECOND'")
        self.c.commit()
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.c,self.request,mode="schedule",worker_sender=self.sender,worker_endpoint=self.endpoint)

    def test_minute_precision_approval_matches_queue_seconds_but_not_time_change(self):
        # Formal CRM freezes YYYY-MM-DD HH:MM, v2 physical queue emits
        # YYYY-MM-DD HH:MM:SS. These must be treated as the same Beijing
        # instant, never as a changed human approval.
        self.c.execute("UPDATE email_outbox SET send_at_beijing=? WHERE id=?",
                       ("2035-11-15 09:00",self.data["id"]))
        self.data["send_at_beijing"]="2035-11-15 09:00"
        import email_outbox_service as EOS
        digest=EOS.compute_content_hash(self.data)
        self.c.execute("""UPDATE email_outbox
            SET content_hash=?,approved_content_hash=? WHERE id=?""",
            (digest,digest,self.data["id"]))
        self.c.commit()
        baseline=EOS.mcp_payload(
            dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",
                (self.data["id"],)).fetchone()),
            include_schedule_time=True,conn=self.c)
        baseline["expected_sender"]=self.sender
        self.assertEqual(baseline["send_at_beijing"],"2035-11-15 09:00")
        frozen={**baseline,"send_at_beijing":"2035-11-15 09:00:00"}
        accepted=PROOF.verify(self.c,frozen,mode="schedule",
            worker_sender=self.sender,worker_endpoint=self.endpoint)
        self.assertEqual(accepted["sender"],self.sender)
        for different in (
            "2035-11-15 09:00:01","2035-11-15 09:01:00",
            "2035-11-15T09:00:00+08:00","2035-11-15 09:00:00Z",
            "not-a-time"):
            with self.subTest(different=different):
                with self.assertRaisesRegex(PROOF.ApprovalProofError,
                                            "Scheduled timestamp"):
                    PROOF.verify(self.c,
                        {**baseline,"send_at_beijing":different},
                        mode="schedule",worker_sender=self.sender,
                        worker_endpoint=self.endpoint)

    def test_cross_sender_endpoint_legacy_port_and_wrong_owner_fail_closed(self):
        for worker_sender,endpoint in (
            ("iris@lanjingchemical.com",self.endpoint),
            (self.sender,"http://127.0.0.1:4193"),
            (self.sender,"http://127.0.0.1:4192")):
            with self.assertRaises(PROOF.ApprovalProofError):
                PROOF.verify(self.c,self.request,mode="schedule",
                    worker_sender=worker_sender,worker_endpoint=endpoint)
        altered={**self.request,"expected_sender":"iris@lanjingchemical.com"}
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.c,altered,mode="schedule")
        self.c.execute("""UPDATE mailbox_transport_profiles
            SET transport_key='http://127.0.0.1:4192'
            WHERE mailbox_account_id=?""",(self.mailbox,))
        self.c.commit()
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.c,self.request,mode="schedule")
        self.c.execute("""UPDATE mailbox_transport_profiles
            SET transport_key=? WHERE mailbox_account_id=?""",
            (self.endpoint,self.mailbox))
        self.c.execute("UPDATE customers SET owner_user_id=? WHERE id='CUS-SECOND'",
                       (self.fx.uid,))
        self.c.commit()
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.c,self.request,mode="schedule")

    def test_frozen_body_and_approval_revocation_fail_both_workers(self):
        self.c.execute("""UPDATE email_outbox SET body_text='Forged content'
            WHERE id='EML-SECOND'""")
        self.c.commit()
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.c,self.request,mode="schedule")
        self.c.execute("""UPDATE email_outbox
            SET body_text=?,approved_content_hash=NULL WHERE id='EML-SECOND'""",
            (self.data["body_text"],))
        self.c.commit()
        with self.assertRaises(PROOF.ApprovalProofError):
            PROOF.verify(self.c,self.request,mode="schedule")

    def test_shared_prepare_handoff_uses_second_account_sender_no_network(self):
        env={"CRM_ACTIVE_COMPANY":"LANJING",
             "CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"1",
             "CRM_PERSONAL_HANDOFF_PREPARE_ENABLED":"1",
             "CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1"}
        with patch.dict(os.environ,env),patch.object(
                WRITER.HOURS,"plan_errors",return_value=[]):
            result=WRITER.prepare_handoff(self.fx.path,self.owner,
                self.data["id"],self.data["content_hash"])
        self.assertTrue(result["created"])
        self.assertFalse(result["email_sent"])
        self.assertFalse(result["remote_queued"])
        self.assertEqual(self.c.execute("""SELECT mailbox_account_id FROM
            personal_email_handoff_intents WHERE email_id='EML-SECOND'"""
            ).fetchone()[0],self.mailbox)
        self.assertEqual(self.c.execute("SELECT status FROM email_outbox WHERE id='EML-SECOND'"
                                        ).fetchone()[0],"approved")


if __name__=="__main__":
    unittest.main()
