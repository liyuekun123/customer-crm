"""Generic 4193 per-account human handoff and receipt proof, fictional only."""
from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

import email_outbox_service as EOS
import multi_sales_mail_hub_handoff_m663 as HANDOFF
from test_multi_sales_m661_transport_preflight import AccountIsolatedTransportTests


class GenericPersonalHandoffTests(unittest.TestCase):
    def setUp(self):
        fixture=AccountIsolatedTransportTests(
            "test_three_real_os_workers_mock_imap_smtp_isolated_no_send")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.conn=fixture.conn
        self.db=fixture.db
        self.hashes=fixture.seed_approvals()
        self.conn.execute("""CREATE TABLE IF NOT EXISTS personal_email_handoff_intents(
            email_id TEXT PRIMARY KEY,
            sales_owner_user_id TEXT NOT NULL,
            mailbox_account_id TEXT NOT NULL,
            approved_content_hash TEXT NOT NULL,
            send_at_beijing TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN
              ('prepared','in_flight','accepted','needs_reconcile',
               'cancel_requested','cancelled','delivery_unknown')),
            remote_msgid TEXT,created_at TEXT NOT NULL,changed_at TEXT NOT NULL
        )""")
        self.when=(datetime.now(ZoneInfo("Asia/Shanghai"))+timedelta(days=9))
        while self.when.weekday()>=5:
            self.when+=timedelta(days=1)
        self.when=self.when.replace(hour=10,minute=0,second=0,microsecond=0)
        self.when=self.when.strftime("%Y-%m-%d %H:%M:%S")
        for idx,(uid,account,sender) in enumerate(fixture.accounts):
            email=f"EML-FICT-M661-{idx}"
            customer=f"CUS-FICT-M661-{idx}"
            self.conn.execute("""UPDATE customers SET country='China',
                tz='Asia/Shanghai' WHERE id=?""",(customer,))
            self.conn.execute("""UPDATE email_outbox SET send_at_beijing=?
                 WHERE id=?""",(self.when,email))
            row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                       (email,)).fetchone())
            digest=EOS.compute_content_hash(row)
            self.hashes[email]=digest
            self.conn.execute("""UPDATE email_outbox SET content_hash=?,
                 approved_content_hash=? WHERE id=?""",(digest,digest,email))
            self.conn.execute("""INSERT INTO personal_email_handoff_intents
              (email_id,sales_owner_user_id,mailbox_account_id,
               approved_content_hash,send_at_beijing,state,
               created_at,changed_at) VALUES(?,?,?,?,?,'in_flight',?,?)""",
              (email,uid,account,digest,self.when,
               "2026-11-01 09:00:00","2026-11-01 09:00:00"))
        self.conn.commit()

    def eid(self,i):
        return f"EML-FICT-M661-{i}"

    def preflight(self,i,*,email=None,hashval=None):
        eid=email or self.eid(i)
        return self.fx.fx._req(i,action="handoff_preflight",
            external_id=eid,expected_hash=hashval or self.hashes[eid],
            send_at_beijing=self.when)

    def receipt(self,i,state):
        eid=self.eid(i)
        spec=self.fx.spec(i)
        return {"external_id":eid,"account_id":spec.account_id,
                "slot":spec.slot,"request_hash":self.hashes[eid],
                "send_at_beijing":self.when,"state":state,
                "smtp_message_id":None,"sent_at":None}

    def test_three_distinct_os_workers_validate_current_handoff_without_sending(self):
        starts=self.fx.fx._start_all()
        self.assertEqual(len({x["pid"] for x in starts}),3)
        for i in range(3):
            result=self.preflight(i)
            self.assertTrue(result["ok"],result)
            self.assertEqual(result["account_id"],self.fx.spec(i).account_id)
            self.assertEqual(result["owner_user_id"],self.fx.accounts[i][0])
            self.assertEqual(result["state"],"validated_offline")
            self.assertEqual(result["network_actions"],0)
            self.assertFalse(result["can_send"])
            self.assertEqual(self.fx.fx._req(
                i,action="list_preview")["counts"],{})

    def test_wrong_owner_cannot_handoff_another_approved_email(self):
        self.fx.fx._start_all()
        resp=self.preflight(0,email=self.eid(1))
        self.assertFalse(resp["ok"])

    def test_missing_or_revoked_handoff_fails_closed(self):
        self.fx.fx._start_all()
        eid=self.eid(1)
        self.conn.execute("""UPDATE personal_email_handoff_intents
               SET state='prepared' WHERE email_id=?""",(eid,))
        self.conn.commit()
        self.assertFalse(self.preflight(1)["ok"])
        self.conn.execute("DELETE FROM personal_email_handoff_intents WHERE email_id=?",
                          (eid,))
        self.conn.commit()
        self.assertFalse(self.preflight(1)["ok"])

    def test_approved_body_edit_and_wrong_clock_are_rejected(self):
        self.fx.fx._start_all()
        eid=self.eid(2)
        self.conn.execute("UPDATE email_outbox SET body_text='Edited' WHERE id=?",
                          (eid,))
        self.conn.commit()
        self.assertFalse(self.preflight(2)["ok"])
        self.conn.execute("""UPDATE email_outbox SET body_text=? WHERE id=?""",
             ("Hello buyer 2.\nBest regards, new.employee@example.test",eid))
        self.conn.commit()
        self.assertFalse(self.fx.fx._req(2,action="handoff_preflight",
              external_id=eid,expected_hash=self.hashes[eid],
              send_at_beijing="2026-11-07 10:00:00")["ok"])

    def test_local_time_policy_denies_weekend(self):
        self.fx.fx._start_all()
        eid=self.eid(0)
        # Identity and hashes are updated together in the synthetic
        # fixture. The *local hours* gate must still refuse the weekend.
        dt=datetime.strptime(self.when,"%Y-%m-%d %H:%M:%S")
        while dt.weekday()!=6:dt+=timedelta(days=1)
        weekend=dt.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute("UPDATE email_outbox SET send_at_beijing=? WHERE id=?",
                          (weekend,eid))
        row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                   (eid,)).fetchone())
        digest=EOS.compute_content_hash(row)
        self.conn.execute("""UPDATE email_outbox
          SET content_hash=?,approved_content_hash=? WHERE id=?""",
          (digest,digest,eid))
        self.conn.execute("""UPDATE personal_email_handoff_intents
          SET approved_content_hash=?,send_at_beijing=? WHERE email_id=?""",
          (digest,weekend,eid))
        self.conn.commit()
        response=self.fx.fx._req(0,action="handoff_preflight",
            external_id=eid,expected_hash=digest,send_at_beijing=weekend)
        self.assertFalse(response["ok"])

    def test_disabled_customer_or_contact_stops_handoff(self):
        self.fx.fx._start_all()
        customer="CUS-FICT-M661-1"
        self.conn.execute("UPDATE customers SET excluded=1 WHERE id=?",
                          (customer,))
        self.conn.commit()
        self.assertFalse(self.preflight(1)["ok"])

    def test_reply_missing_parent_rejects_new_thread_creation(self):
        self.fx.fx._start_all()
        eid=self.eid(2)
        self.conn.execute("""UPDATE email_outbox SET
            reply_to_inbound_id='INB-FICT-UNKNOWN',
            in_reply_to='<parent@example.test>',
            references_json='["<parent@example.test>"]'
            WHERE id=?""",(eid,))
        row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                   (eid,)).fetchone())
        digest=EOS.compute_content_hash(row)
        self.conn.execute("""UPDATE email_outbox SET content_hash=?,
            approved_content_hash=? WHERE id=?""",(digest,digest,eid))
        self.conn.execute("""UPDATE personal_email_handoff_intents
            SET approved_content_hash=? WHERE email_id=?""",(digest,eid))
        self.conn.commit()
        outcome=self.fx.fx._req(2,action="handoff_preflight",
            external_id=eid,expected_hash=digest,send_at_beijing=self.when)
        self.assertFalse(outcome["ok"])

    def test_attachment_without_human_binary_receipt_fails_closed(self):
        self.fx.fx._start_all()
        eid=self.eid(1)
        self.conn.execute("""UPDATE email_outbox SET attachments_json='["/tmp/fake.pdf"]'
             WHERE id=?""",(eid,))
        row=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                   (eid,)).fetchone())
        digest=EOS.compute_content_hash(row)
        self.conn.execute("""UPDATE email_outbox SET content_hash=?,
            approved_content_hash=? WHERE id=?""",(digest,digest,eid))
        self.conn.execute("""UPDATE personal_email_handoff_intents
          SET approved_content_hash=? WHERE email_id=?""",(digest,eid))
        self.conn.commit()
        resp=self.fx.fx._req(1,action="handoff_preflight",
             external_id=eid,expected_hash=digest,send_at_beijing=self.when)
        self.assertFalse(resp["ok"])

    def test_queued_receipt_distinct_from_sent_confirmation(self):
        self.fx.fx._start_all()
        eid=self.eid(0)
        result=self.fx.fx._req(0,action="receipt_reconcile",
             external_id=eid,expected_hash=self.hashes[eid],
             receipt=self.receipt(0,"queued"))
        self.assertEqual(result["next_action"],"pending_no_send")
        self.assertFalse(result["delivery_confirmed"])
        self.assertFalse(result["retry_allowed"])
        self.assertEqual(result["smtp_messages_sent"],0)

    def test_unknown_delivery_after_crash_never_retries_automatically(self):
        self.fx.fx._start_all()
        eid=self.eid(2)
        self.conn.execute("""UPDATE personal_email_handoff_intents
             SET state='delivery_unknown' WHERE email_id=?""",(eid,))
        self.conn.commit()
        result=self.fx.fx._req(2,action="receipt_reconcile",
            external_id=eid,expected_hash=self.hashes[eid],
            receipt=self.receipt(2,"delivery_unknown"))
        self.assertEqual(result["next_action"],"manual_reconcile_no_retry")
        self.assertFalse(result["retry_allowed"])
        self.assertFalse(result["can_send"])

    def test_cancel_receipt_is_not_delivery(self):
        self.fx.fx._start_all()
        eid=self.eid(1)
        self.conn.execute("""UPDATE personal_email_handoff_intents
           SET state='cancel_requested' WHERE email_id=?""",(eid,))
        self.conn.commit()
        result=self.fx.fx._req(1,action="receipt_reconcile",
             external_id=eid,expected_hash=self.hashes[eid],
             receipt=self.receipt(1,"cancelled"))
        self.assertEqual(result["next_action"],"cancelled_no_send")
        self.assertFalse(result["delivery_confirmed"])

    def test_forged_sent_receipt_and_cross_account_receipt_rejected(self):
        self.fx.fx._start_all()
        eid=self.eid(0)
        forged=self.receipt(0,"queued")
        forged["smtp_message_id"]="<fake@example.test>"
        self.assertFalse(self.fx.fx._req(0,action="receipt_reconcile",
            external_id=eid,expected_hash=self.hashes[eid],
            receipt=forged)["ok"])
        crossed=self.receipt(0,"queued")
        crossed["slot"]=self.fx.spec(1).slot
        self.assertFalse(self.fx.fx._req(0,action="receipt_reconcile",
            external_id=eid,expected_hash=self.hashes[eid],
            receipt=crossed)["ok"])


if __name__=="__main__":
    unittest.main()
