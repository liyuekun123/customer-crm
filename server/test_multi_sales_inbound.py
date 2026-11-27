"""M6-03 isolated account inbox cursor, personal signature and legacy gates."""
from __future__ import annotations

import os
import sqlite3
import unittest
from unittest.mock import patch

import httpx

import db
import email_outbox_service as EOS
import luoke_business_context as LBC
import multi_sales_email_policy as POLICY
import multi_sales_identity as IDS
import multi_sales_inbound as INBOUND
import multi_sales_mailbox as MAIL


class AccountInboxAndSignatureTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.c)
        for name,user,port in (("b","usr_b",4193),("c","usr_c",4194)):
            self.c.execute(
                "INSERT INTO crm_users(id,username,display_name,role,status) "
                "VALUES(?,?,?,?,?)",
                (user,"sales"+name,name.upper(),"sales","active"),
            )
            account="mail_"+name
            self.c.execute(
                "INSERT INTO channel_accounts(id,company_id,channel,address_normalized,"
                "verification_status,enabled) VALUES(?,'LANJING','email',?,'verified',1)",
                (account,name+"@lanjingchemical.com"),
            )
            self.c.execute("INSERT INTO user_channel_bindings(user_id,account_id,is_default) "
                           "VALUES(?,?,1)",(user,account))
            self.c.execute("INSERT INTO crm_user_preferences(user_id,default_email_account_id) "
                           "VALUES(?,?)",(user,account))
            self.c.execute(
                "INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status)"
                "VALUES(?,?,'ready')",(account,"http://127.0.0.1:"+str(port)),
            )
            self.c.execute("INSERT INTO email_account_signatures("
                           "account_id,signature_text,signature_html)"
                           "VALUES(?,?,?)",(account,name.upper()+" personal signature",
                                            "<b>"+name.upper()+" personal signature</b>"))

    def tearDown(self):
        self.c.close()

    def mock_transport(self):
        def handler(request):
            port=request.url.port
            who="b" if port==4193 else "c"
            if request.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING",
                    "mailbox_id":who+"@lanjingchemical.com","read_only":False,
                })
            if request.url.path=="/imap/bootstrap":
                return httpx.Response(200,json={
                    "ok":True,"uidvalidity":"generation-"+who,"after_uid":10,
                })
            if request.url.path=="/imap/replies":
                return httpx.Response(200,json={
                    "ok":True,"uidvalidity":"generation-"+who,
                    "records":[{"uid":"11","kind":"reply"}],
                })
            raise AssertionError("Unexpected API "+request.url.path)
        return MAIL.EmailAccountTransport(
            transport=httpx.MockTransport(handler),
            allowed_ports={4193,4194},
        )

    def test_account_cursors_are_separate_and_only_advance_after_ack(self):
        reader=self.mock_transport()
        b=INBOUND.read_batch(self.c,owner_user_id="usr_b",account_id="mail_b",
                             stream="replies",transport=reader)
        c=INBOUND.read_batch(self.c,owner_user_id="usr_c",account_id="mail_c",
                             stream="replies",transport=reader)
        self.assertEqual(b["uidvalidity"],"generation-b")
        self.assertEqual(c["uidvalidity"],"generation-c")
        self.assertEqual(b["records"][0]["uid"],"11")
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_account_sync_cursors").fetchone()[0],0)
        self.assertTrue(INBOUND.mark_processed(
            self.c,account_id="mail_b",stream="replies",folder="INBOX",
            uidvalidity="generation-b",uid=11,
        ))
        self.assertFalse(INBOUND.mark_processed(
            self.c,account_id="mail_b",stream="replies",folder="INBOX",
            uidvalidity="generation-b",uid=11,
        ))
        self.assertEqual(INBOUND.current_cursor(
            self.c,"mail_b","replies","INBOX")["last_uid"],11)
        self.assertEqual(INBOUND.current_cursor(
            self.c,"mail_c","replies","INBOX")["last_uid"],0)
        self.assertTrue(INBOUND.mark_processed(
            self.c,account_id="mail_c",stream="replies",folder="INBOX",
            uidvalidity="generation-c",uid=11,
        ))
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM email_account_message_receipts").fetchone()[0],2)

    def test_sender_mismatch_and_generation_rebase_fail_closed(self):
        reader=self.mock_transport()
        with self.assertRaises(MAIL.MailboxIdentityError):
            INBOUND.read_batch(self.c,owner_user_id="usr_c",account_id="mail_b",
                               stream="replies",transport=reader)
        INBOUND.mark_processed(self.c,account_id="mail_b",stream="replies",
                               folder="INBOX",uidvalidity="generation-b",uid=11)
        with self.assertRaises(INBOUND.InboundIdentityError):
            INBOUND.mark_processed(self.c,account_id="mail_b",stream="replies",
                                   folder="INBOX",uidvalidity="new-generation",uid=12)
        with self.assertRaises(INBOUND.InboundIdentityError):
            INBOUND.mark_processed(self.c,account_id="mail_b",stream="replies",
                                   folder="INBOX",uidvalidity="generation-b",uid=9)

    def test_canonical_old_signature_is_replaced_before_approval_hash(self):
        self.c.execute("INSERT INTO customers(id,name,owner_user_id) "
                       "VALUES('CUS-B','Test Buyer','usr_b')")
        plain=LBC.ensure_email_signature("Hello buyer.")
        html=LBC.ensure_email_html_signature(plain)
        self.c.execute(
            "INSERT INTO email_outbox(id,customer_id,status,approval_status,"
            "body_text,body_html) VALUES("
            "'EML-FAKE','CUS-B','awaiting_approval','awaiting_approval',?,?)",
            (plain,html),
        )
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            result=POLICY.freeze_new_draft(self.c,"EML-FAKE")
            self.assertTrue(result["ready"],result)
            after=dict(self.c.execute(
                "SELECT * FROM email_outbox WHERE id='EML-FAKE'"
            ).fetchone())
            self.assertIn("B personal signature",after["body_text"])
            self.assertIn("B personal signature",after["body_html"])
            self.assertNotIn(LBC.EMAIL_SIGNATURE_TEXT.strip(),after["body_text"])
            if LBC.PUBLIC_BRAND == "lanjing":
                self.assertIn("Best regards,",after["body_text"])
            self.assertEqual(after["content_hash"],EOS.compute_content_hash(after))
            self.assertFalse(POLICY.approval_identity_errors(self.c,after))

    def test_rich_reply_stays_untouched_until_signed_review(self):
        self.c.execute("INSERT INTO customers(id,name,owner_user_id) "
                       "VALUES('CUS-B','Test Buyer','usr_b')")
        original=LBC.ensure_email_signature("A rich hand-edited reply")
        html="<p>Important hand-edited original HTML</p>"
        self.c.execute(
            "INSERT INTO email_outbox(id,customer_id,status,approval_status,"
            "body_text,body_html) VALUES("
            "'EML-RICH','CUS-B','awaiting_approval','awaiting_approval',?,?)",
            (original,html),
        )
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            POLICY.freeze_new_draft(self.c,"EML-RICH")
            after=dict(self.c.execute(
                "SELECT * FROM email_outbox WHERE id='EML-RICH'"
            ).fetchone())
            self.assertEqual(after["body_html"],html)
            self.assertTrue(POLICY.approval_identity_errors(self.c,after))

    def test_owner_only_signature_settings_and_approval_invalidation(self):
        import multi_sales_signature_settings as SIGN
        self.c.execute(
            "INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-B','Fake Buyer','usr_b')"
        )
        self.c.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,status,approval_status,mailbox_account_id,
                 sales_owner_user_id,approved_content_hash)
               VALUES('EML-APPROVED','CUS-B','approved','approved','mail_b',
                      'usr_b','old-hash')"""
        )
        self.c.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,status,approval_status,mailbox_account_id,
                 sales_owner_user_id,email_mcp_msgid)
               VALUES('EML-SCHEDULED','CUS-B','scheduled','approved','mail_b',
                      'usr_b','fake-scheduled-job')"""
        )
        before_c=SIGN.get(self.c,"usr_c","mail_c")
        with self.assertRaises(SIGN.PersonalSignatureError):
            SIGN.save(self.c,"usr_c","mail_b",signature_text="Wrong update",show_logo=True)
        with self.assertRaisesRegex(SIGN.PersonalSignatureError,"centrally managed"):
            SIGN.save(self.c,"usr_b","mail_b",signature_text="Forbidden logo removal",show_logo=False)
        change=SIGN.save(self.c,"usr_b","mail_b",
                         signature_text="B updated signature\nEmail: b@lanjingchemical.com",
                         show_logo=True)
        self.assertTrue(change["changed"])
        self.assertEqual(change["approvals_revoked"],1)
        after=SIGN.get(self.c,"usr_b","mail_b")
        self.assertIn("B updated signature",after["signature_text"])
        self.assertIn("mailto:b@lanjingchemical.com",after["signature_html"])
        self.assertEqual(SIGN.get(self.c,"usr_c","mail_c")["version"],before_c["version"])
        a=self.c.execute("SELECT status,approval_status,approved_content_hash "
                         "FROM email_outbox WHERE id='EML-APPROVED'").fetchone()
        self.assertEqual(tuple(a),("awaiting_approval","awaiting_approval",None))
        b=self.c.execute("SELECT status,email_mcp_msgid FROM email_outbox "
                         "WHERE id='EML-SCHEDULED'").fetchone()
        self.assertEqual(tuple(b),("scheduled","fake-scheduled-job"))
        again=SIGN.save(self.c,"usr_b","mail_b",
                        signature_text="B updated signature\nEmail: b@lanjingchemical.com",
                        show_logo=True)
        self.assertFalse(again["changed"])

    def test_old_global_inbox_workers_blocked_only_when_multi_mode(self):
        import email_reply_sync as REPLY
        import email_bounce_sync as BOUNCE
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            reply=REPLY.sync_once()
            bounce=BOUNCE.sync_once()
        self.assertEqual(reply["blocked"],"multi_account_inbound_not_activated")
        self.assertEqual(bounce["blocked"],"multi_account_bounce_ingestion_not_activated")
        self.assertEqual(reply["applied"],0)
        self.assertEqual(bounce["applied"],0)


if __name__=="__main__":
    unittest.main()
