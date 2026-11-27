"""Email Tools read-only preflight tests: synthetic domains and mocked DNS."""
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import email_address_basic_check as BASIC
import router_email_address_tools as ROUTES


def mx_pass(email,check_mx=True):
    assert check_mx is True
    return {"syntax_ok":True,"result":"通过","mx_status":"ok",
            "mx_records":["mail.synthetic.test"],"is_public":False}


def mx_missing(email,check_mx=True):
    return {"syntax_ok":True,"result":"无MX","mx_status":"none",
            "mx_records":[],"is_public":False}


def mx_transient(email,check_mx=True):
    return {"syntax_ok":True,"result":"待核验","mx_status":"error",
            "mx_records":[],"is_public":False}


class EmailAddressToolTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="synthetic-address-tool-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.c.execute(
            """INSERT INTO customers(id,name,created_at,updated_at)
               VALUES('CUS-TOOL','Synthetic Buyer','now','now')""")
        self.c.execute(
            """INSERT INTO contacts(id,customer_id,email,verify_result,is_do_not_send)
               VALUES('CON-TOOL','CUS-TOOL','buyer@synthetic.test','待核验',0)""")
        self.c.commit()
        self.app=FastAPI()
        self.app.include_router(ROUTES.router)
        self.client=TestClient(self.app)

    def tearDown(self):
        self.c.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def snapshot(self):
        return {t:tuple(tuple(x) for x in self.c.execute(
            "SELECT * FROM "+t+" ORDER BY id"))
            for t in ("contacts","email_bounces","email_outbox","change_log")}

    def test_ok_mx_is_not_mailbox_exists(self):
        before=self.snapshot()
        res=BASIC.inspect(self.c,"Buyer@synthetic.test",checker=mx_pass)
        self.assertEqual(res["status"],"domain_ready")
        self.assertEqual(res["mx_records"],["mail.synthetic.test"])
        self.assertEqual(res["matched_contacts"],1)
        self.assertFalse(res["mailbox_exists_confirmed"])
        self.assertFalse(res["sent"])
        self.assertFalse(res["crm_changed"])
        self.assertEqual(self.snapshot(),before)

    def test_missing_mx_is_blocked_and_dns_timeout_is_unknown(self):
        self.assertEqual(BASIC.inspect(
            self.c,"buyer@synthetic.test",checker=mx_missing)["status"],"blocked")
        self.assertEqual(BASIC.inspect(
            self.c,"buyer@synthetic.test",checker=mx_transient)["status"],"unknown")

    def test_confirmed_permanent_bounce_dominates_valid_mx(self):
        self.c.execute(
            """INSERT INTO email_bounces(
                id,customer_id,recipient,imap_folder,imap_uid,match_status,
                status_code,created_at)
               VALUES('BN-TOOL','CUS-TOOL','Buyer@Synthetic.Test',
                      'INBOX',1,'applied','5.1.1','now')""")
        self.c.commit()
        res=BASIC.inspect(self.c,"buyer@synthetic.test",checker=mx_pass)
        self.assertEqual(res["status"],"blocked")
        self.assertEqual(res["known_permanent_bounces"],1)
        self.assertEqual(res["recipient_not_found_count"],1)
        self.assertEqual(res["bounce_reasons"][0]["category"],"recipient_not_found")
        self.assertEqual(res["bounce_reasons"][0]["dsn_status"],"5.1.1")

    def test_spanish_550_no_such_user_is_shared_as_reason_not_private_mail(self):
        self.c.execute(
            """INSERT INTO email_bounces(
                id,customer_id,recipient,imap_folder,imap_uid,match_status,
                status_code,diagnostic,bounced_at,mailbox_account_id,created_at)
               VALUES('BN-SPANISH','CUS-TOOL','BUYER@synthetic.test',
                      'INBOX',11,'applied','5.0.0',
                      'smtp; 550 No existe ese usuario en este dominio',
                      '2026-10-28 21:00:13',NULL,'now')""")
        self.c.commit()
        a=BASIC.inspect(self.c,"buyer@synthetic.test",checker=mx_pass)
        b=BASIC.inspect(self.c,"BUYER@SYNTHETIC.TEST",checker=mx_pass)
        self.assertEqual(a["status"],"blocked")
        self.assertEqual(a["label"],"CRM 已记录：收件人不存在")
        self.assertEqual(a["bounce_reasons"],b["bounce_reasons"])
        e=a["bounce_reasons"][0]
        self.assertEqual(e["category"],"recipient_not_found")
        self.assertEqual(e["smtp_reply_code"],"550")
        self.assertEqual(e["dsn_status"],"5.0.0")
        self.assertEqual(e["occurred_at"],"2026-10-28 21:00:13")
        self.assertNotIn("mailbox_account_id",str(a))
        self.assertNotIn("diagnostic",str(a))

    def test_550_spamhaus_must_not_be_mislabeled_missing_recipient(self):
        self.c.execute(
            """INSERT INTO email_bounces(
                id,customer_id,recipient,imap_folder,imap_uid,match_status,
                action,status_code,diagnostic,bounced_at,created_at)
               VALUES('BN-POLICY','CUS-TOOL','buyer@synthetic.test',
                      'INBOX',12,'applied','failed','5.0.0',
                      'smtp; 550 sender domain is listed by Spamhaus DBL',
                      '2026-10-28 14:25:25','now')""")
        self.c.commit()
        r=BASIC.inspect(self.c,"buyer@synthetic.test",checker=mx_pass)
        self.assertEqual(r["status"],"blocked")
        self.assertEqual(r["recipient_not_found_count"],0)
        self.assertEqual(r["bounce_reasons"][0]["category"],"sender_policy_rejection")

    def test_bounce_from_unmatched_foreign_message_is_not_trusted_evidence(self):
        self.c.execute(
            """INSERT INTO email_bounces(
                id,recipient,imap_folder,imap_uid,match_status,
                status_code,diagnostic,bounced_at,created_at)
               VALUES('BN-UNMATCHED','buyer@synthetic.test','INBOX',13,
                      'unmatched','5.1.1','smtp; 550 user unknown',
                      '2026-10-28 21:00:13','now')""")
        self.c.commit()
        r=BASIC.inspect(self.c,"buyer@synthetic.test",checker=mx_pass)
        self.assertEqual(r["status"],"domain_ready")
        self.assertEqual(r["recipient_not_found_count"],0)
        self.assertEqual(r["bounce_reasons"],[])

    def test_existing_suppression_is_not_released(self):
        self.c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-TOOL'")
        self.c.commit()
        res=BASIC.inspect(self.c,"buyer@synthetic.test",checker=mx_pass)
        self.assertEqual(res["status"],"blocked")
        self.assertEqual(res["known_suppressed_contacts"],1)
        self.assertEqual(self.c.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-TOOL'"
        ).fetchone()[0],1)

    def test_temporary_421_is_warning_not_permanent_invalid_address(self):
        self.c.execute(
            """INSERT INTO email_temporary_delivery_failures
               (id,recipient,status_code,smtp_reply_code,occurred_at,
                imap_folder,imap_uidvalidity,imap_uid,created_at)
               VALUES('TEMP-1','buyer@synthetic.test','','421',
                      '2026-10-28 22:40:00','INBOX','100','10','2026-10-28 22:41:00')""")
        self.c.commit()
        before=self.snapshot()
        report=BASIC.inspect(self.c,"buyer@synthetic.test",checker=mx_pass)
        self.assertEqual(report["status"],"delivery_warning")
        self.assertEqual(report["known_temporary_failures"],1)
        self.assertEqual(report["known_permanent_bounces"],0)
        self.assertEqual(report["latest_temporary_failure"],"2026-10-28 22:40:00")
        self.assertFalse(report["mailbox_exists_confirmed"])
        self.assertFalse(report["history_complete"])
        self.assertEqual(self.snapshot(),before)

    def test_invalid_input_single_address_only_and_no_dns_call(self):
        with patch.object(BASIC.EC,"check") as check:
            for bad in ("broken","a@example.com,b@example.com","a@example.com\nBcc:x",
                        "a@localhost","x"*255+"@synthetic.test"):
                self.assertEqual(BASIC.inspect(self.c,bad)["status"],"blocked")
        check.assert_not_called()

    def test_route_returns_report_without_database_writes(self):
        before=self.snapshot()
        with patch.object(ROUTES,"get_conn",side_effect=lambda:db.get_conn(self.path)), \
             patch.object(BASIC.EC,"check",side_effect=mx_pass) as dns:
            response=self.client.post(
                "/api/tools/email-address-check",json={"email":"buyer@synthetic.test"})
            self.assertEqual(response.status_code,200,response.text)
            self.assertTrue(response.json()["ok"])
            self.assertEqual(response.json()["report"]["status"],"domain_ready")
            self.assertEqual(dns.call_count,1)
            too_long=self.client.post(
                "/api/tools/email-address-check",json={"email":"a"*260})
            self.assertEqual(too_long.status_code,422)
        self.assertEqual(self.snapshot(),before)


if __name__=="__main__":
    unittest.main()
