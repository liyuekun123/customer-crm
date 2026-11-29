"""Confirmed withdrawal -> verified alternate -> new approval, no live calls."""
import json
import unittest
from unittest.mock import patch,Mock
import test_qev_contact_recovery_v1 as FIX
import lanjing_qev_contact_recovery as R
import lanjing_recipient_purpose_recovery as P
import email_outbox_service as EOS
import multi_sales_personal_handoff_m645 as H
import crm_contact_research_service as C

class PurposeRecoveryTests(unittest.TestCase):
    def setUp(self):
        f=FIX.ContactRecoveryV1Tests("test_p01_invalid_creates_one_durable_event_never_dnc")
        f.setUp();self.addCleanup(f.doCleanups)
        self.f=f;self.c=f.conn
        f.customer(domain="example.test")
        f.contact("CON-BAD","investors@example.test",role="Investor Relations")
        f.qev("investors@example.test",status="passed",verdict="valid",safe=True)
        self.c.execute(H.SCHEMA)
        self.c.execute("""INSERT INTO tasks(id,customer_id,action,due_date,kind,status,is_send,task_type,processing_state,created_at,updated_at)
            VALUES('TSK-OLD','CUS-SYN','Review','2026-11-29','waiting','open',0,'first_touch','awaiting_scheduled_send','2026-11-29','2026-11-29')""")
        for eid,status,approval,remote,meta in (
            ("EML-PARENT","cancelled","revoked","REMOTE-SYN",{}),
            ("EML-CLONE","awaiting_approval","awaiting_approval",None,{"restored_personal_cancelled_schedule":True,"supersedes_email_id":"EML-PARENT"})):
            m={"id":eid,"customer_id":"CUS-SYN","contact_id":"CON-BAD","task_id":"TSK-OLD","to_addr":"investors@example.test","cc":"","subject":"Old subject","body_text":"Old body","body_html":"Old body","attachments_json":"[]","status":status,"approval_status":approval,"email_mcp_msgid":remote,"mailbox_account_id":"mail_alex_lanjing","sales_owner_user_id":"usr_alex","ai_metadata_json":json.dumps(meta),"created_at":"2026-11-29","updated_at":"2026-11-29"}
            m["content_hash"]=EOS.compute_content_hash(m)
            self.c.execute("INSERT INTO email_outbox("+",".join(m)+") VALUES("+",".join("?" for _ in m)+")",tuple(m.values()))
        self.c.execute("INSERT INTO personal_email_handoff_intents VALUES('EML-PARENT','usr_alex','mail_alex_lanjing','old-hash','2026-11-30','cancelled','REMOTE-SYN','2026-11-29','2026-11-29')")
        self.c.execute("INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,contact_id,outbox_id,updated_at) VALUES('CUS-SYN','awaiting_approval','2026-11-29','CON-BAD','EML-CLONE','2026-11-29')")
        self.c.commit()

    def test_seed_idempotent_valid_qev_unchanged(self):
        self.assertEqual(P.seed(self.c),1)
        self.assertEqual(P.seed(self.c),0)
        self.assertEqual(self.f._job()["verification_reason"],P.REASON)
        self.assertEqual(self.c.execute("SELECT verdict FROM crm_qev_verifications WHERE email='investors@example.test'").fetchone()[0],"valid")
        self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE id='TSK-OLD'").fetchone()[0],"needs_contact_replacement")
        self.assertTrue(self.c.execute("SELECT review_held_at FROM email_outbox WHERE id='EML-CLONE'").fetchone()[0])

    def test_stop_or_uncertain_cancel_never_seed(self):
        self.c.execute("UPDATE customers SET status='不再开发'")
        self.assertEqual(P.seed(self.c),0)
        self.c.execute("UPDATE customers SET status='待开发'")
        self.c.execute("UPDATE personal_email_handoff_intents SET state='delivery_unknown'")
        self.assertEqual(P.seed(self.c),0)

    def test_no_alternative_queues_bounded_research(self):
        P.seed(self.c)
        job=R.advance_one(self.c,self.f._job())
        self.assertEqual(job["state"],"researching")
        self.assertEqual(self.c.execute("SELECT status FROM crm_procurement_research WHERE customer_id='CUS-SYN'").fetchone()[0],"deferred")

    def test_pending_info_queues_then_real_mx_and_qev_proof(self):
        self.f.contact("CON-INFO","info@example.test",source=C.SOURCE_PREFIX+":https://example.test/contact",role="",verified=False)
        self.c.execute("UPDATE contacts SET verify_note=?,notes=? WHERE id='CON-INFO'",(C.PENDING_VERIFY_NOTE,"页面摘录：Contact info@example.test"))
        P.seed(self.c)
        with patch("quickemailverification_service.gate",return_value={"allowed":False,"reason":"qev_verification_pending"}) as gate:
            job=R.advance_one(self.c,self.f._job())
        self.assertEqual(job["state"],"verifying_email")
        self.assertEqual(gate.call_args.args[1],"info@example.test")
        self.f.qev("info@example.test",status="passed",verdict="valid",safe=True)
        self.c.execute("INSERT INTO crm_qev_mx_domains(domain,mx_status,record_count,checked_at,valid_until) VALUES('example.test','ok',1,'2026-11-29 00:00:00','2099-01-01')")
        self.c.execute("INSERT INTO crm_qev_mx_audit(email,domain,checked_at,mx_status,source,provider_skipped) VALUES('info@example.test','example.test','2026-11-29 00:00:00','ok','test',0)")
        job=R.advance_one(self.c,self.f._job())
        self.assertEqual(job["state"],"existing_email_protected")
        self.assertEqual(job["selected_contact_id"],"CON-INFO")
        self.assertEqual(self.c.execute("SELECT verify_result FROM contacts WHERE id='CON-INFO'").fetchone()[0],"通过")

    def test_atomic_new_draft_updates_intake_and_task(self):
        self.f.contact("CON-GOOD","buyer@example.test")
        self.f.qev("buyer@example.test",status="passed",verdict="valid",safe=True)
        P.seed(self.c)
        job=R.advance_one(self.c,self.f._job());self.c.commit()
        self.assertEqual(job["state"],"existing_email_protected")
        with (patch("multi_sales_original_draft_m632._mine",return_value=({},{})),
              patch("multi_sales_email_policy.ai_sender_context",return_value={**self.f._test_sender(),"mailbox_account_id":"mail_alex_lanjing"}),
              patch("email_ai_provider.provider_status",return_value={"mode":"codex","effective_model":"synthetic"})):
            result=R.write_ready_one(self.c,job,author=self.f._fake_author,create_fn=self.f._fake_create_draft,
                receipt_fn=lambda c,actor,eid:{"ok":True,"found":False,"status":"not_found","email_id":eid})
        self.assertTrue(result["created"],result)
        self.assertEqual(tuple(self.c.execute("SELECT contact_id,outbox_id FROM crm_intake_trial_jobs").fetchone()),("CON-GOOD","EML-NEW-SYN"))
        self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE id='TSK-OLD'").fetchone()[0],"awaiting_email_approval")
        self.assertEqual(self.c.execute("SELECT status FROM email_outbox WHERE id='EML-CLONE'").fetchone()[0],"cancelled")
        self.assertEqual(tuple(self.c.execute("SELECT status,approved_at,scheduled_at,sent_at FROM email_outbox WHERE id='EML-NEW-SYN'").fetchone()),("awaiting_approval",None,None,None))
        self.assertEqual(P.seed(self.c),0)

    def test_unsafe_receipt_never_calls_writer(self):
        self.f.contact("CON-GOOD","buyer@example.test")
        self.f.qev("buyer@example.test",status="passed",verdict="valid",safe=True)
        P.seed(self.c)
        job=R.advance_one(self.c,self.f._job());self.c.commit()
        author=Mock(side_effect=AssertionError("no AI"))
        with patch("multi_sales_original_draft_m632._mine",return_value=({},{})):
            result=R.write_ready_one(self.c,job,author=author,create_fn=self.f._fake_create_draft,
                receipt_fn=lambda *a:{"ok":True,"found":True,"status":"scheduled"})
        self.assertFalse(result["created"]);author.assert_not_called()
        self.assertEqual(self.c.execute("SELECT status FROM email_outbox WHERE id='EML-CLONE'").fetchone()[0],"awaiting_approval")

    def test_future_cancelled_clone_immediately_held(self):
        import multi_sales_cancelled_review_m700 as RESTORE
        self.c.execute("DELETE FROM email_outbox WHERE id='EML-CLONE'")
        self.c.execute("UPDATE crm_intake_trial_jobs SET outbox_id='EML-PARENT'")
        parent=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-PARENT'").fetchone())
        result=RESTORE.create(self.c,parent,"usr_alex")
        clone=dict(self.c.execute("SELECT * FROM email_outbox WHERE id=?",(result["new_id"],)).fetchone())
        self.assertTrue(clone["review_held_at"])
        self.assertEqual(clone["status"],"awaiting_approval")
        self.assertIsNone(clone["approved_content_hash"])
        self.assertEqual(P.seed(self.c),1)
        self.assertEqual(P.seed(self.c),0)

    def test_eligible_ordinary_cancel_not_recovered(self):
        self.c.execute("UPDATE contacts SET email='buyer@example.test',role='Procurement Manager' WHERE id='CON-BAD'")
        for raw in self.c.execute("SELECT * FROM email_outbox").fetchall():
            m=dict(raw);m["to_addr"]="buyer@example.test"
            self.c.execute("UPDATE email_outbox SET to_addr=?,content_hash=? WHERE id=?",(m["to_addr"],EOS.compute_content_hash(m),m["id"]))
        self.assertEqual(P.seed(self.c),0)

    def test_higher_priority_pending_not_bypassed(self):
        self.f.contact("CON-BUYER","buyer@example.test",verified=False)
        self.f.contact("CON-INFO","info@example.test",role="",verified=True)
        self.f.qev("info@example.test",status="passed",verdict="valid",safe=True)
        P.seed(self.c)
        with patch("quickemailverification_service.gate",return_value={"allowed":False,"reason":"qev_verification_pending"}) as gate:
            job=R.advance_one(self.c,self.f._job())
        self.assertEqual(job["state"],"verifying_email")
        self.assertEqual(gate.call_count,1)
        self.assertEqual(gate.call_args.args[1],"buyer@example.test")
