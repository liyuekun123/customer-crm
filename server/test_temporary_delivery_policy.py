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
    def dsn(self,i,uid=None,status_code="4.3.0",diagnostic="smtp; 451 4.3.0 temporary server failure"):
        addr=f"buyer{i}@example.test";mid=f"<sent{i}@example.test>";eid=f"EML-{i}"
        self.c.execute("INSERT OR IGNORE INTO contacts(id,customer_id,name,email,is_do_not_send,verify_result) VALUES(?,'CUS-X',?,?,0,'通过')",(f"CON-{i}",f"Buyer {i}",addr))
        self.c.execute("INSERT OR IGNORE INTO email_outbox(id,customer_id,contact_id,to_addr,status,smtp_message_id,sent_at,delivery_status) VALUES(?,'CUS-X',?,?,'sent',?,'2026-11-26 21:00:00','smtp_accepted_all')",(eid,f"CON-{i}",addr,mid))
        return {"folder":"acct:mail_x:INBOX","imap_uidvalidity":"42","uid":str(uid or i),"recipient":addr,"action":"failed","status_code":status_code,"diagnostic":diagnostic,"original_message_id":mid,"original_recipient_confirmed":True,"bounced_at":"2026-11-27 03:47:16"}
    def test_mailbox_full_422_and_522_now_mark_permanent_dnc(self):
        d4=self.dsn(1,status_code="4.2.2",diagnostic="smtp; 452-4.2.2 inbox is out of storage space")
        r4=B.ingest_bounce(self.c,d4)
        self.assertEqual(r4["match_status"],"applied")
        self.assertTrue(r4["recipient_invalid"])
        self.assertEqual(tuple(self.c.execute("SELECT is_do_not_send,verify_result,email_status FROM contacts WHERE id='CON-1'").fetchone()),(1,"退信","bounce"))
        d5=self.dsn(2,status_code="5.2.2",diagnostic="smtp; 554 5.2.2 mailbox full; QuotaExceededException")
        r5=B.ingest_bounce(self.c,d5)
        self.assertEqual(r5["match_status"],"applied")
        self.assertTrue(r5["recipient_invalid"])
        self.assertEqual(tuple(self.c.execute("SELECT is_do_not_send,verify_result,email_status FROM contacts WHERE id='CON-2'").fetchone()),(1,"退信","bounce"))
    def test_cached_valid_is_preserved_and_transient_4xx_cooldown_expires(self):
        with patch.object(P,"now_str",return_value=self.now):
            d=self.dsn(1)
            self.assertEqual(B.ingest_bounce(self.c,d)["match_status"],"temporary_applied")
            self.assertTrue(B.ingest_bounce(self.c,d)["duplicate"])
            self.assertEqual(self.c.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-1'").fetchone()[0],0)
            self.assertTrue(P.cooldown(self.c,d["recipient"],self.now))
            self.assertTrue(D.errors(self.c,{"customer_id":"CUS-X","to_addr":d["recipient"]}))
            self.c.execute("INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,valid_until,updated_at,safe_to_send,accept_all,disposable) VALUES(?,'passed','valid','2026-11-26 13:00:00','2026-11-27 00:00:00','2026-11-26 13:00:00',1,0,0)",(d["recipient"],))
            row=self.c.execute("SELECT * FROM crm_qev_verifications").fetchone()
            self.assertEqual(Q.assess_cached(self.c,row,d["recipient"],now=self.now)["reason"],"temporary_delivery_cooldown")
            self.assertTrue(Q.assess_cached(self.c,row,d["recipient"],now="2026-12-05 07:00:00")["allowed"])
            self.assertEqual(self.c.execute("SELECT verdict FROM crm_qev_verifications").fetchone()[0],"valid")
