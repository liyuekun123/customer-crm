import sqlite3,unittest
from unittest.mock import patch
import db,email_bounce_service as B,temporary_delivery_policy as P
import lanjing_qev_contact_recovery as R
import quickemailverification_service as Q
import qev_delivery_policy as D

class TemporaryDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:");self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close);db.init_db(self.c);Q.ensure_schema(self.c);R.ensure_schema(self.c)
        self.c.execute("INSERT INTO customers(id,name,owner_user_id,country,tz,domain,status) VALUES('CUS-X','Synthetic Chemicals','usr_alex','印度','Asia/Kolkata','example.test','已发邮件')")
        self.now="2026-11-27 07:00:00"
    def dsn(self,i,uid=None):
        addr=f"buyer{i}@example.test";mid=f"<sent{i}@example.test>";eid=f"EML-{i}"
        self.c.execute("INSERT OR IGNORE INTO contacts(id,customer_id,name,email,is_do_not_send,verify_result) VALUES(?,'CUS-X',?,?,0,'通过')",(f"CON-{i}",f"Buyer {i}",addr))
        self.c.execute("INSERT OR IGNORE INTO email_outbox(id,customer_id,contact_id,to_addr,status,smtp_message_id,sent_at,delivery_status) VALUES(?,'CUS-X',?,?,'sent',?,'2026-11-26 21:00:00','smtp_accepted_all')",(eid,f"CON-{i}",addr,mid))
        return {"folder":"acct:mail_x:INBOX","imap_uidvalidity":"42","uid":str(uid or i),"recipient":addr,"action":"failed","status_code":"4.2.2","diagnostic":"smtp; 452-4.2.2 inbox is out of storage space","original_message_id":mid,"original_recipient_confirmed":True,"bounced_at":"2026-11-27 03:47:16"}
    def test_three_distinct_full_pause_and_no_duplicate_qev(self):
        with patch.object(P,"now_str",return_value=self.now):
            d=self.dsn(1)
            self.assertEqual(B.ingest_bounce(self.c,d)["match_status"],"temporary_applied")
            self.assertTrue(B.ingest_bounce(self.c,d)["duplicate"])
            self.assertEqual(self.c.execute("SELECT count(*) FROM crm_contact_recovery_jobs").fetchone()[0],1)
            self.assertEqual(P.full_sequence(self.c,"CUS-X"),{"buyer1@example.test"})
            self.assertFalse(P.research_paused(self.c,"CUS-X"))
            self.assertTrue(P.cooldown(self.c,d["recipient"],self.now))
            self.assertTrue(D.errors(self.c,{"customer_id":"CUS-X","to_addr":d["recipient"]}))
            self.assertEqual(self.c.execute("SELECT delivery_status FROM email_outbox WHERE id='EML-1'").fetchone()[0],"temporary_delivery_failure")
            B.ingest_bounce(self.c,self.dsn(1,uid=19))
            B.ingest_bounce(self.c,self.dsn(2))
            self.assertFalse(P.research_paused(self.c,"CUS-X"))
            B.ingest_bounce(self.c,self.dsn(3))
            self.assertTrue(P.research_paused(self.c,"CUS-X"))
            self.assertEqual(len(P.full_sequence(self.c,"CUS-X")),3)
            self.assertEqual(self.c.execute("SELECT count(*) FROM crm_contact_recovery_jobs WHERE state='needs_human'").fetchone()[0],2)
            self.assertEqual(self.c.execute("SELECT sum(is_do_not_send) FROM contacts").fetchone()[0],0)
            self.assertEqual(self.c.execute("SELECT count(*) FROM crm_qev_api_audit").fetchone()[0],0)
            self.assertEqual(self.c.execute("SELECT count(*) FROM email_bounces").fetchone()[0],0)
            self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox WHERE status<>'sent'").fetchone()[0],0)
    def test_cached_valid_is_preserved_and_cooldown_expires(self):
        with patch.object(P,"now_str",return_value=self.now):
            d=self.dsn(1);B.ingest_bounce(self.c,d)
            self.c.execute("INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,valid_until,updated_at,safe_to_send,accept_all,disposable) VALUES(?,'passed','valid','2026-11-26 13:00:00','2026-11-27 00:00:00','2026-11-26 13:00:00',1,0,0)",(d["recipient"],))
            row=self.c.execute("SELECT * FROM crm_qev_verifications").fetchone()
            self.assertEqual(Q.assess_cached(self.c,row,d["recipient"],now=self.now)["reason"],"temporary_delivery_cooldown")
            self.assertTrue(Q.assess_cached(self.c,row,d["recipient"],now="2026-12-05 07:00:00")["allowed"])
            self.assertEqual(self.c.execute("SELECT verdict FROM crm_qev_verifications").fetchone()[0],"valid")
