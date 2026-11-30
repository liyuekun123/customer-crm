"""Real schema, isolated DB; no paid calls or SMTP."""
import os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import db
import quickemailverification_service as Q
import qev_durable_intents as I
import qev_delivery_policy as D

class ReachabilityTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        self.path=Path(d.name)/"fixture.db"
        self.c=db.get_conn(str(self.path));self.addCleanup(self.c.close)
        db.init_db(self.c);Q.ensure_schema(self.c)
        self.c.execute("INSERT INTO customers(id,name,status) VALUES('CUS-X','Fixture','待开发')")
        self.c.execute("INSERT INTO contacts(id,customer_id,name,email,verify_result,is_do_not_send) VALUES('CON-A','CUS-X','Old','old@example.test','通过',0),('CON-B','CUS-X','New','new@example.test','通过',0)")
        self.c.commit()
        p=patch.object(Q,"required",return_value=True);p.start();self.addCleanup(p.stop)
    def sent(self):
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,smtp_status,delivery_status,smtp_message_id,sent_at)
          VALUES('EML-X','CUS-X','CON-A','old@example.test','sent','sent','smtp_accepted_all','<fixture@example.test>','2026-11-01 09:00:00')""")
        self.c.commit()
    def test_history_exact_address_no_paid_verdict_and_read_only_final_gate(self):
        self.sent()
        proof=Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A")
        self.assertTrue(proof["allowed"])
        self.assertEqual(proof["evidence_id"],"EML-X")
        self.c.rollback()
        self.assertEqual(I.drain(self.c),1)
        r=self.c.execute("SELECT status,verdict,attempts FROM crm_qev_verifications").fetchone()
        self.assertEqual(tuple(r),("historical_reachable",None,0))
        self.assertEqual(D.errors(self.c,{"customer_id":"CUS-X","to_addr":"old@example.test"}),[])
        self.assertFalse(Q.gate(self.c,"new@example.test",customer_id="CUS-X",contact_id="CON-B")["allowed"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM crm_qev_api_audit").fetchone()[0],0)
    def test_new_queue_survives_rollback_and_contact_change_is_not_replayed(self):
        self.assertFalse(Q.gate(self.c,"new@example.test",customer_id="CUS-X",contact_id="CON-B")["allowed"])
        self.c.rollback()
        self.assertIsNone(self.c.execute("SELECT status FROM crm_qev_verifications").fetchone())
        self.assertEqual(I.drain(self.c),1)
        self.assertEqual(self.c.execute("SELECT status FROM crm_qev_verifications").fetchone()[0],"queued")
        self.assertEqual(I.drain(self.c),0)
        Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A")
        self.c.rollback()
        self.c.execute("UPDATE contacts SET email='changed@example.test' WHERE id='CON-A'");self.c.commit()
        I.drain(self.c)
        self.assertIsNone(self.c.execute("SELECT status FROM crm_qev_verifications WHERE email='old@example.test'").fetchone())
    def test_later_bounce_and_invalid_not_overridden(self):
        self.sent()
        self.c.execute("UPDATE email_outbox SET last_bounce_at='2026-11-02 09:00:00',delivery_status='bounced' WHERE id='EML-X'")
        self.assertIsNone(Q.historical_reachability(self.c,"old@example.test",customer_id="CUS-X"))
        self.c.execute("UPDATE email_outbox SET last_bounce_at=NULL,delivery_status='smtp_accepted_all' WHERE id='EML-X'")
        self.c.execute("INSERT INTO crm_qev_verifications(email,status,verdict,updated_at) VALUES('old@example.test','blocked','invalid','2026-11-03')")
        self.assertFalse(Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A")["allowed"])
        self.assertTrue(D.errors(self.c,{"customer_id":"CUS-X","to_addr":"old@example.test"}))
    def test_paid_valid_never_overrides_later_permanent_failure(self):
        self.sent()
        self.c.execute("""INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,valid_until,updated_at,safe_to_send,accept_all,disposable)
          VALUES('old@example.test','passed','valid','2026-10-31','2026-11-14','2026-10-31',1,0,0)""")
        self.c.execute("UPDATE email_outbox SET last_bounce_at='2026-11-02 09:00:00',delivery_status='bounced' WHERE id='EML-X'")
        self.c.commit()
        r=Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A")
        self.assertEqual(r["reason"],"qev_later_delivery_failure_requires_review")
        self.assertTrue(D.errors(self.c,{"customer_id":"CUS-X","to_addr":"old@example.test"}))
        self.assertEqual(self.c.execute("SELECT verdict FROM crm_qev_verifications").fetchone()[0],"valid")
        self.assertEqual(self.c.execute("SELECT count(*) FROM crm_qev_api_audit").fetchone()[0],0)

    def test_unsafe_accept_all_card_is_not_enough_but_official_proof_still_works(self):
        row={"checked_at":"2026-11-01","valid_until":"2026-11-02","verdict":"valid","status":"uncertain","safe_to_send":0,"accept_all":1,"role_email":0,"disposable":0}
        with patch.object(Q,"_contact_evidence",return_value=({},"original_card")):
            a=Q.assess_cached(self.c,row,"old@example.test",customer_id="CUS-X",contact_id="CON-A")
            self.assertFalse(a["allowed"])
            self.assertEqual(a["risk_reason"],"unsafe_accept_all_card_only")
        with patch.object(Q,"_contact_evidence",return_value=({},"official_exact_address")):
            self.assertTrue(Q.assess_cached(self.c,row,"old@example.test",customer_id="CUS-X",contact_id="CON-A")["allowed"])

    def test_signed_unmatched_dsn_is_review_hold_only(self):
        import json
        self.sent()
        self.c.execute("PRAGMA foreign_keys=OFF")
        self.c.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-X'")
        self.c.execute("UPDATE email_outbox SET sales_owner_user_id='usr_alex',mailbox_account_id='mail_syn' WHERE id='EML-X'")
        self.c.execute("INSERT INTO user_channel_bindings(user_id,account_id,permission) VALUES('usr_alex','mail_syn','owner')")
        self.c.execute("""INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,valid_until,updated_at,safe_to_send,accept_all,disposable)
          VALUES('old@example.test','passed','valid','2026-10-31','2026-11-14','2026-10-31',1,0,0)""")
        record={"kind":"bounce","_imap_receipt_proof":{"verified":True,"version":"m710-ed25519-imap-scan-v1"},
                "bounces":[{"recipient":"old@example.test","original_recipient_confirmed":True,"action":"failed","status_code":"5.0.0","bounced_at":"2026-11-01 09:00:30","original_message_id":None}]}
        self.c.execute("""INSERT INTO email_account_inbound_review(account_id,stream,folder,uidvalidity,uid,reason,evidence_json,assigned_user_id)
            VALUES('mail_syn','bounces','INBOX','1',1,'no_original_message_id',?,'usr_alex')""",(json.dumps(record),))
        self.c.commit()
        self.assertEqual(Q.gate(self.c,"old@example.test",customer_id="CUS-X")["reason"],"signed_bounce_pending_review")
        self.assertTrue(D.errors(self.c,{"customer_id":"CUS-X","to_addr":"old@example.test"}))
        self.assertEqual(self.c.execute("SELECT status,delivery_status FROM email_outbox").fetchone()[1],"smtp_accepted_all")
        self.assertEqual(self.c.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-A'").fetchone()[0],0)
        self.c.execute("UPDATE email_account_inbound_review SET assigned_user_id='usr_other'")
        self.assertEqual(Q.gate(self.c,"old@example.test",customer_id="CUS-X")["reason"],"signed_bounce_pending_review")
        self.c.execute("UPDATE user_channel_bindings SET active=0 WHERE account_id='mail_syn'")
        self.assertTrue(Q.gate(self.c,"old@example.test",customer_id="CUS-X")["allowed"])
        self.c.execute("UPDATE user_channel_bindings SET active=1 WHERE account_id='mail_syn'")
        record["_imap_receipt_proof"]["verified"]=False
        self.c.execute("UPDATE email_account_inbound_review SET evidence_json=?",(json.dumps(record),))
        self.assertTrue(Q.gate(self.c,"old@example.test",customer_id="CUS-X")["allowed"])

    def test_revoked_historical_proof_does_not_queue_paid_check(self):
        self.sent()
        self.assertTrue(Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A")["allowed"])
        self.c.commit()
        self.c.execute("UPDATE email_outbox SET last_bounce_at='2026-11-02 09:00:00',delivery_status='bounced' WHERE id='EML-X'")
        self.c.commit()
        self.assertEqual(Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A")["reason"],"historical_reachability_requires_review")
        self.assertTrue(D.errors(self.c,{"customer_id":"CUS-X","to_addr":"old@example.test"}))
        self.assertEqual(self.c.execute("SELECT count(*) FROM crm_qev_verifications WHERE status='queued'").fetchone()[0],0)

    def test_smtp_submission_without_acceptance_not_evidence(self):
        self.sent()
        self.c.execute("UPDATE email_outbox SET delivery_status='delivery_unknown' WHERE id='EML-X'")
        self.assertIsNone(Q.historical_reachability(self.c,"old@example.test"))
    def test_worker_skips_paid_call_for_queued_historical_address(self):
        Q.gate(self.c,"old@example.test",customer_id="CUS-X",contact_id="CON-A");self.c.commit()
        self.sent()
        with patch.dict(os.environ,{Q.KEY_ENV:"fixture"}),patch("db.get_conn",side_effect=lambda:db_connection(self.path)),patch.object(Q,"_mx_lookup") as mx:
            result=Q.run_background(limit=1,transport=lambda *a: self.fail("paid request"))
        self.assertEqual(result["api_calls"],0)
        mx.assert_not_called()
        self.assertEqual(self.c.execute("SELECT status FROM crm_qev_verifications").fetchone()[0],"historical_reachable")

def db_connection(path):
    c=sqlite3.connect(path);c.row_factory=sqlite3.Row;return c
