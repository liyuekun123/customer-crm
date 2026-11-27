"""Contact-binding safety for approved follow-up scheduling; synthetic SQLite only."""
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_followup_service as FOLLOWUP


class ApprovedRecipientBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.conn = db.get_conn(str(Path(tmp.name) / "synthetic.db"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        now = datetime.datetime.now()
        due = (now - datetime.timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        created = (now - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-TEST','Synthetic Polymer Ltd','已发邮件',?,?)""",
            (created, created),
        )
        for cid, addr in (
            ("CON-CHOICE", "buyer@synthetic.example"),
            ("CON-SECOND", "office@synthetic.example"),
        ):
            self.conn.execute(
                """INSERT INTO contacts(id,customer_id,email,is_primary,is_fallback,
                   is_do_not_send,verify_result,email_mx,verified_at)
                   VALUES(?,'CUS-TEST',?,0,0,0,'通过',1,?)""",
                (cid, addr, created),
            )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,kind,task_type,is_send,status,
               action,due_date,created_at,updated_at)
               VALUES('TSK-TEST','CUS-TEST','follow_up','bounce_recovery',1,
               'open','Follow up via email to a different accepted contact',?,?,?)""",
            (due, created, created),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,contact_id,task_id,to_addr,
               status,approval_status,send_at_beijing,created_at,updated_at)
               VALUES('EML-TEST','CUS-TEST','CON-CHOICE','TSK-TEST',
               'buyer@synthetic.example','approved','approved',?,?,?)""",
            (due, created, created),
        )
        self.conn.execute(
            """INSERT INTO email_followup_generation(id,task_id,customer_id,
               contact_id,provider,prompt_version,input_hash,status,outbox_id,created_at,updated_at)
               VALUES('FUP-TEST','TSK-TEST','CUS-TEST','CON-CHOICE','test',
               'v-test','dummy','generated','EML-TEST',?,?)""",
            (created, created),
        )
        self.conn.commit()
        guard = patch.object(FOLLOWUP.CLS, "automatic_outreach_guard",
                             return_value={"allowed": True})
        guard.start()
        self.addCleanup(guard.stop)

    def test_picks_the_approved_contact_not_ambiguous_generic_selection(self):
        self.assertEqual(FOLLOWUP._pick_contact(self.conn, "CUS-TEST")[1],
                         "ambiguous_email_contact")
        self.assertEqual(FOLLOWUP.pre_send_followup_errors(
            self.conn, "EML-TEST", action="schedule"), [])

    def test_verified_replied_buyer_overrides_old_generic_primary_before_new_thread(self):
        self.conn.execute(
            """UPDATE contacts SET is_primary=1,role='General R&D'
               WHERE id='CON-SECOND'"""
        )
        self.conn.execute(
            """UPDATE contacts SET name='Synthetic Buyer',
               role='Procurement Manager',role_class='采购',
               source='LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:INB-FAKE:customer_reply'
               WHERE id='CON-CHOICE'"""
        )
        winner,reason=FOLLOWUP._pick_contact(self.conn,"CUS-TEST")
        self.assertIsNone(reason)
        self.assertEqual(winner["id"],"CON-CHOICE")
        # Once a real message is already sent in one thread, later true
        # followups must NOT silently switch recipient and corrupt headers.
        self.conn.execute(
            """UPDATE email_outbox SET status='sent',sent_at='2026-10-27 10:00',
               smtp_message_id='<synthetic-sent@fake.invalid>'
               WHERE id='EML-TEST'"""
        )
        original,reason=FOLLOWUP._pick_contact(
            self.conn,"CUS-TEST",preserve_sent_thread=True)
        self.assertEqual(original["id"],"CON-CHOICE")

    def test_unverified_replier_cannot_win_even_with_buyer_role(self):
        self.conn.execute(
            """UPDATE contacts SET name='Synthetic Buyer',
               role='Procurement Manager',role_class='采购',
               source='LUOKE_REPLIED_CONTACT:LUOKE:inbound_email:INB-FAKE:customer_reply',
               verify_result='待核验',email_mx=NULL
               WHERE id='CON-CHOICE'"""
        )
        contact,reason=FOLLOWUP._pick_contact(self.conn,"CUS-TEST")
        self.assertIsNone(contact)
        self.assertEqual(reason,"ambiguous_email_contact")

    def test_changed_to_address_is_blocked_even_when_other_contact_is_eligible(self):
        self.conn.execute("UPDATE email_outbox SET to_addr='office@synthetic.example' WHERE id='EML-TEST'")
        self.conn.commit()
        errors = FOLLOWUP.pre_send_followup_errors(self.conn, "EML-TEST", action="schedule")
        self.assertTrue(any("收件地址与原审核联系人不一致" in e for e in errors), errors)

    def test_bounced_or_suppressed_original_contact_is_still_blocked(self):
        self.conn.execute(
            "UPDATE contacts SET is_do_not_send=1,verify_result='退信' WHERE id='CON-CHOICE'"
        )
        self.conn.commit()
        errors = FOLLOWUP.pre_send_followup_errors(self.conn, "EML-TEST", action="schedule")
        self.assertIn("半自动跟进发送前复核未通过：preferred_contact_not_sendable", errors)

    def test_generation_and_approved_contact_mismatch_is_blocked(self):
        self.conn.execute(
            "UPDATE email_followup_generation SET contact_id='CON-SECOND' WHERE id='FUP-TEST'"
        )
        self.conn.commit()
        errors = FOLLOWUP.pre_send_followup_errors(self.conn, "EML-TEST", action="schedule")
        self.assertIn("半自动跟进生成联系人与审批邮件联系人不一致", errors)

    def test_wrong_customer_or_extra_to_is_blocked(self):
        self.conn.execute(
            "UPDATE email_outbox SET to_addr='buyer@synthetic.example, office@synthetic.example' WHERE id='EML-TEST'"
        )
        self.conn.commit()
        errors = FOLLOWUP.pre_send_followup_errors(self.conn, "EML-TEST", action="schedule")
        self.assertTrue(any("收件地址与原审核联系人不一致" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
