"""Isolated QEV-invalid customer recovery regression; never live providers."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_outbox_service as EOS
import lanjing_qev_contact_recovery as R
import quickemailverification_service as QEV


class ContactRecoveryV1Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/"recovery_test.sqlite")
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        QEV.ensure_schema(self.conn)
        R.ensure_schema(self.conn)
        self.conn.commit()
        env=patch.dict(os.environ,{
            "CRM_QEV_REQUIRE_BEFORE_AI":"1",
            "CRM_QEV_API_KEY":"not-real-test-only"},clear=False)
        env.start();self.addCleanup(env.stop)
        scope=patch("company_runtime_scope.active_company",
                    return_value="LANJING")
        scope.start();self.addCleanup(scope.stop)

    def customer(self,customer_id="CUS-SYN",domain="sample.example.test"):
        self.conn.execute("""INSERT INTO customers(
            id,name,owner_user_id,status,country,tz,domain,excluded)
            VALUES(?,'Synthetic Masterbatch Group','usr_alex','待开发',
                   '日本','Asia/Tokyo',?,0)""",(customer_id,domain))

    def contact(self,contact_id,email,*,customer_id="CUS-SYN",
                source="Independent company contacts",role="Procurement Manager",
                verified=True,blocked=False):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,name,role,source,email,
            verify_result,email_mx,verified_at,is_do_not_send)
            VALUES(?,?,'Buyer Test',?,?,?,?,
                   ?,?,?)""",
            (contact_id,customer_id,role,source,email,
             "通过" if verified else "待核验",
             1 if verified else 0,
             "2026-11-26 08:00:00" if verified else None,
             int(blocked)))

    def qev(self,email,*,status="blocked",verdict="invalid",safe=False):
        self.conn.execute("""INSERT INTO crm_qev_verifications(
          email,status,verdict,reason,safe_to_send,accept_all,disposable,
          checked_at,valid_until,updated_at)
          VALUES(?,?,?,?,?,0,0,'2026-11-26 10:00:00',
                 '2099-01-01 00:00:00','2026-11-26 10:00:00')""",
          (email,status,verdict,"rejected_email",int(safe)))

    def _backfill(self):
        r=R.backfill_invalid(self.conn);self.conn.commit()
        return r

    def _job(self,customer_id="CUS-SYN"):
        row=self.conn.execute(
            "SELECT * FROM crm_contact_recovery_jobs WHERE customer_id=?",
            (customer_id,)).fetchone()
        return dict(row) if row else None

    def test_p01_invalid_creates_one_durable_event_never_dnc(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self.conn.commit()
        self.assertEqual(self._backfill()["created"],1)
        self.assertEqual(self._backfill()["created"],0)
        job=self._job()
        self.assertEqual(job["failed_contact_id"],"CON-BAD")
        self.assertEqual(job["state"],"pending")
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_contact_recovery_events").fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE id='CON-BAD'"
        ).fetchone()[0],0)
        self.assertFalse(self.conn.execute("SELECT 1 FROM email_outbox").fetchone())

    def test_p02_alt_contact_qev_pass_then_ready_without_ai(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-GOOD","buyer@example.test")
        self.qev("bad@example.test")
        self.qev("buyer@example.test",status="passed",verdict="valid",safe=True)
        self._backfill()
        outcome=R.advance_one(self.conn,self._job())
        self.conn.commit()
        self.assertEqual(outcome["state"],"ready_for_draft")
        self.assertEqual(outcome["selected_contact_id"],"CON-GOOD")
        self.assertFalse(self.conn.execute("SELECT 1 FROM email_outbox").fetchone())

    def test_p02_invalid_does_not_mark_other_contacts_invalid(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-OTHER","buyer@example.test")
        self.qev("bad@example.test")
        self._backfill()
        with patch.object(QEV,"gate",
            return_value={"allowed":False,"reason":"qev_verification_pending"}):
            state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"verifying_email")
        self.assertEqual(self.conn.execute(
            "SELECT verify_result FROM contacts WHERE id='CON-OTHER'"
        ).fetchone()[0],"通过")

    def test_p03_no_candidate_queues_existing_research_job(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.conn.commit()
        self.assertEqual(state["state"],"researching")
        row=self.conn.execute(
            "SELECT status,attempt_count FROM crm_procurement_research"
        ).fetchone()
        self.assertEqual(row["status"],"deferred")
        self.assertEqual(row["attempt_count"],0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_contact_recovery_events").fetchone()[0],4)

    def test_p05_existing_unapproved_email_is_never_mutated(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-GOOD","buyer@example.test")
        self.qev("bad@example.test")
        self.qev("buyer@example.test",status="passed",verdict="valid",safe=True)
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,to_addr,subject,body_text,status,
          approval_status,created_at,updated_at)
          VALUES('EML-SYN','CUS-SYN','CON-BAD','bad@example.test',
                'Important synthetic subject','Synthetic text','awaiting_approval',
                'awaiting_approval','2026-11-26','2026-11-26')""")
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.conn.commit()
        self.assertEqual(state["state"],"existing_email_protected")
        row=self.conn.execute(
            "SELECT to_addr,subject,status FROM email_outbox WHERE id='EML-SYN'"
        ).fetchone()
        self.assertEqual(tuple(row),(
            "bad@example.test","Important synthetic subject","awaiting_approval"))
        self.assertEqual(state["selected_contact_id"],"CON-GOOD")

    def test_existing_contact_sales_desk_is_never_eligible(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-SALES","sales@example.test",
                     source="Official company sales page",role="Sales Manager")
        self.qev("bad@example.test")
        self.qev("sales@example.test",status="passed",verdict="valid",safe=True)
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"researching")
        self.assertIsNone(state["selected_contact_id"])

    def test_p03_research_budget_exhaustion_goes_to_human(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.conn.execute(
            "UPDATE crm_procurement_research SET attempt_count=3")
        state=R._queue_research(self.conn,{**state,"state":"researching"})
        self.assertEqual(state["state"],"needs_human")

    def test_failed_email_address_change_breaks_old_address_binding(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self.conn.execute(
            "UPDATE contacts SET email='corrected@example.test'"
            " WHERE id='CON-BAD'")
        self.conn.commit()
        self.assertEqual(R.backfill_invalid(self.conn)["created"],0)

    def test_same_email_cross_customer_has_independent_job_scopes(self):
        for cid in ("CUS-A","CUS-B"):
            self.customer(cid)
            self.contact("CON-"+cid,"bad@example.test",customer_id=cid)
        self.qev("bad@example.test")
        result=self._backfill()
        self.assertEqual(result["created"],2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM crm_contact_recovery_jobs").fetchone()[0],2)

    def test_reconcile_limit_no_infinite_retry_on_waiting_qev(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-GOOD","buyer@example.test")
        self.qev("bad@example.test")
        self._backfill()
        with patch.object(QEV,"gate",
             return_value={"allowed":False,"reason":"qev_verification_pending"}):
            first=R.reconcile(self.conn,limit=10,seed=False)
            second=R.reconcile(self.conn,limit=10,seed=False)
        self.assertEqual(first["processed"],1)
        self.assertEqual(second["processed"],0)

    def _test_sender(self):
        return {"user_id":"usr_alex","mailbox_account_id":"MAIL-SYN",
                "signature_hash":"synthetic-sender-test-only"}

    def _fake_author(self,conn,customer,contact):
        return ("Polymer additive supply for "+customer["name"],
                "Dear Buyer,\n\nWe supply antioxidants and UV absorbers.\n"
                "Would you be interested in a brief specification review?\n",
                "ai_provider")

    def _fake_create_draft(self,conn,customer,contact,task_id,draft):
        attrs={
          "to_addr":contact["email"],"cc":"",
          "subject":draft["subject"],"body_text":draft["body"],
          "body_html":draft["body"],"attachments_json":"[]",
          "send_at_beijing":"2026-12-03 08:00:00"}
        digest=EOS.compute_content_hash(attrs)
        conn.execute("""INSERT INTO email_outbox(
           id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,
           body_html,attachments_json,send_at_beijing,content_hash,
           status,approval_status,created_at,updated_at)
           VALUES('EML-NEW-SYN',?,?,?,?,?,?,?,?,?,?,?,
                  'awaiting_approval','awaiting_approval',?,?)""",
          (customer["id"],contact["id"],task_id,attrs["to_addr"],
           attrs["cc"],attrs["subject"],attrs["body_text"],
           attrs["body_html"],attrs["attachments_json"],
           attrs["send_at_beijing"],digest,
           "2026-11-26 11:00:00","2026-11-26 11:00:00"))
        return {"created":True,"outbox_id":"EML-NEW-SYN"}

    def _ready(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-GOOD","buyer@example.test")
        self.qev("bad@example.test")
        self.qev("buyer@example.test",status="passed",verdict="valid",safe=True)
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.conn.commit()
        return state

    def test_p04_complete_invalid_to_new_draft_for_new_customer(self):
        state=self._ready()
        self.assertEqual(state["state"],"ready_for_draft")
        with (patch("multi_sales_email_policy.ai_sender_context",
                    return_value=self._test_sender()),
              patch("email_ai_provider.provider_status",
                    return_value={"mode":"codex","effective_model":"synthetic"})):
            result=R.write_ready_one(
                self.conn,state,author=self._fake_author,
                create_fn=self._fake_create_draft)
        self.assertTrue(result["created"],result)
        self.assertFalse(result["approved"])
        self.assertFalse(result["sent"])
        self.assertEqual(self._job()["state"],"awaiting_approval")
        self.assertEqual(self._job()["new_email_id"],"EML-NEW-SYN")
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-NEW-SYN'"
        ).fetchone())
        self.assertEqual(row["to_addr"],"buyer@example.test")
        self.assertEqual(row["status"],"awaiting_approval")
        self.assertIsNone(row["in_reply_to"])
        self.assertIsNone(row["scheduled_at"])
        self.assertIsNone(row["sent_at"])
        self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM email_outbox WHERE to_addr='bad@example.test'"
        ).fetchone())

    def test_p05_original_unapproved_only_replaced_with_signed_proof(self):
        state=self._ready()
        initial={
          "to_addr":"bad@example.test","cc":"",
          "subject":"Old synthetic draft","body_text":"Old body",
          "body_html":"Old body","attachments_json":"[]",
          "send_at_beijing":"2026-12-03 08:00:00"}
        oldhash=EOS.compute_content_hash(initial)
        self.conn.execute("""INSERT INTO tasks(
           id,customer_id,action,due_date,kind,status,is_send,
           task_type,created_at,updated_at)
           VALUES('TSK-OLD','CUS-SYN','Review old first touch',
                  '2026-11-26','waiting','open',0,'first_touch',
                  '2026-11-26','2026-11-26')""")
        self.conn.execute("""INSERT INTO email_outbox(
           id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,
           body_html,attachments_json,send_at_beijing,content_hash,
           status,approval_status,created_at,updated_at)
           VALUES('EML-OLD-SYN','CUS-SYN','CON-BAD','TSK-OLD',
                  ?,?,?,?,?,?, ?,?,
                  'awaiting_approval','awaiting_approval',
                  '2026-11-26 10:00:00','2026-11-26 10:00:00')""",
           (initial["to_addr"],initial["cc"],initial["subject"],
            initial["body_text"],initial["body_html"],initial["attachments_json"],
            initial["send_at_beijing"],oldhash))
        self.conn.commit()
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"existing_email_protected")
        # The synthetic receipt callback stands in for a VALID original
        # 4193 signed not_found, *never* an assumed absence of a remote job.
        def signed_old(conn,job,receipt_fn=None):
            self.assertEqual(
                receipt_fn(conn,"usr_alex","EML-OLD-SYN")["status"],
                "not_found")
            return dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-OLD-SYN'"
            ).fetchone())
        with (patch.object(R,"_old_draft_for_atomic_replacement",
                           side_effect=signed_old),
              patch("multi_sales_email_policy.ai_sender_context",
                    return_value=self._test_sender()),
              patch("email_ai_provider.provider_status",
                    return_value={"mode":"codex","effective_model":"synthetic"})):
            result=R.write_ready_one(
                self.conn,state,author=self._fake_author,
                create_fn=self._fake_create_draft,
                receipt_fn=lambda _conn,actor,id:{
                    "ok":True,"found":False,"status":"not_found",
                    "email_id":id})
        self.assertTrue(result["created"],result)
        old=self.conn.execute(
            "SELECT status,subject,body_text FROM email_outbox WHERE id='EML-OLD-SYN'"
        ).fetchone()
        self.assertEqual(tuple(old),("cancelled","Old synthetic draft","Old body"))
        new=self.conn.execute(
            "SELECT status,in_reply_to,scheduled_at,sent_at FROM email_outbox WHERE id='EML-NEW-SYN'"
        ).fetchone()
        self.assertEqual(tuple(new),("awaiting_approval",None,None,None))
        self.assertEqual(self._job()["new_email_id"],"EML-NEW-SYN")

    def test_p05_signed_receipt_unavailable_preserves_original_no_ai(self):
        state=self._ready()
        with (patch.object(R,"_old_draft_for_atomic_replacement",
             side_effect=RuntimeError("recovery_signed_4193_receipt_unavailable")),
              patch("multi_sales_email_policy.ai_sender_context",
                    side_effect=AssertionError("must not reach provider"))):
            result=R.write_ready_one(
                self.conn,state,author=lambda *_:self.fail(
                    "AI must not run before a signed no-job receipt"),
                create_fn=self._fake_create_draft)
        self.assertFalse(result["created"])
        self.assertEqual(self._job()["state"],"needs_human")
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM email_outbox").fetchone())

    def test_p01_excluded_customer_is_audited_not_researched(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self.conn.execute(
            "UPDATE customers SET excluded=1,exclude_reason=? WHERE id=?",
            ("Intake not cleared for outreach","CUS-SYN"))
        self.conn.commit()
        self.assertEqual(self._backfill()["created"],1)
        state=self._job()
        self.assertEqual(state["state"],"needs_human")
        self.assertIn("excluded",state["last_reason"])
        self.assertIsNone(state["next_worker_at"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_notifications WHERE kind=? "
            "AND is_resolved=0",
            ("qev_contact_recovery_needs_human",)
        ).fetchone()[0],1)
        self._backfill()
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_notifications WHERE kind=?",
            ("qev_contact_recovery_needs_human",)
        ).fetchone()[0],1)
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM crm_procurement_research").fetchone())
        self.assertEqual(R.reconcile(
            self.conn,limit=4,seed=True)["processed"],0)

    def test_research_cooldown_preserved_without_deferred_idle_loop(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self._backfill()
        initial=R.advance_one(self.conn,self._job())
        self.conn.execute(
            """UPDATE crm_procurement_research
               SET status='done_no_buyer',attempt_count=1,
                   next_due_at='2099-12-01 09:00:00'""")
        updated=R.advance_one(self.conn,{
            **initial,"state":"researching"})
        row=self.conn.execute(
            "SELECT status,next_due_at FROM crm_procurement_research"
        ).fetchone()
        self.assertEqual(row["status"],"done_no_buyer")
        self.assertEqual(row["next_due_at"],"2099-12-01 09:00:00")
        self.assertEqual(updated["next_worker_at"],"2099-12-01 09:00:00")

    def test_customer_details_expose_recovery_without_charging_qev(self):
        import queries
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.conn.commit()
        before=self.conn.execute(
            "SELECT count(*) FROM crm_qev_api_audit").fetchone()[0]
        item=queries.customer_card(self.conn,"CUS-SYN")
        self.assertEqual(item["contact_recovery_jobs"][0]["state"],
                         state["state"])
        self.assertEqual(len(item["contact_recovery_jobs"][0]["history"]),4)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_qev_api_audit").fetchone()[0],before)

    def test_p05_old_approved_or_scheduled_thread_fails_closed(self):
        state=self._ready()
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,to_addr,status,approval_status,
          approved_at,scheduled_at,sent_at,created_at,updated_at)
          VALUES('EML-LOCKED','CUS-SYN','CON-BAD','bad@example.test',
                 'scheduled','approved','2026-11-26 12:00:00',
                 '2026-11-27 12:00:00',NULL,
                 '2026-11-26','2026-11-26')""")
        self.conn.commit()
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"existing_email_protected")
        with patch("multi_sales_email_policy.ai_sender_context",
                   side_effect=AssertionError("must not reach AI")):
            result=R.write_ready_one(
                self.conn,state,
                author=lambda *_:self.fail("AI without immutable old proof"),
                create_fn=self._fake_create_draft)
        self.assertFalse(result["created"])
        row=self.conn.execute(
            "SELECT status,approved_at,scheduled_at FROM email_outbox"
            " WHERE id='EML-LOCKED'").fetchone()
        self.assertEqual(tuple(row),(
            "scheduled","2026-11-26 12:00:00","2026-11-27 12:00:00"))
        self.assertEqual(self._job()["state"],"needs_human")

    def test_p05_new_draft_creation_failure_rolls_back_old_cancel(self):
        state=self._ready()
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,to_addr,subject,status,
          approval_status,created_at,updated_at)
          VALUES('EML-OLD-SYN','CUS-SYN','CON-BAD','bad@example.test',
                 'Old protected subject','awaiting_approval',
                 'awaiting_approval','2026-11-26','2026-11-26')""")
        self.conn.commit()
        state=R.advance_one(self.conn,self._job())
        def signed_original(conn,job,receipt_fn=None):
            return dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-OLD-SYN'"
            ).fetchone()) | {"task_id":"TSK-SYN"}
        with (patch.object(R,"_old_draft_for_atomic_replacement",
                           side_effect=signed_original),
              patch("multi_sales_email_policy.ai_sender_context",
                    return_value=self._test_sender()),
              patch("email_ai_provider.provider_status",
                    return_value={"mode":"codex","effective_model":"synthetic"})):
            result=R.write_ready_one(
                self.conn,state,author=self._fake_author,
                create_fn=lambda *_:{"created":False,
                                     "blocked":"synthetic_outbox_failure"})
        self.assertFalse(result["created"])
        row=self.conn.execute(
            "SELECT status,subject FROM email_outbox WHERE id='EML-OLD-SYN'"
        ).fetchone()
        self.assertEqual(tuple(row),(
            "awaiting_approval","Old protected subject"))

    def test_p05_already_sent_original_preserves_thread_and_new_buyer_gets_new_approval(self):
        state=self._ready()
        self.conn.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,to_addr,subject,body_text,status,
          approval_status,sent_at,created_at,updated_at)
          VALUES('EML-HISTORY','CUS-SYN','CON-BAD','bad@example.test',
                 'Actual historical sent subject','Do not modify',
                 'sent','approved','2026-11-23 11:00:00',
                 '2026-11-23','2026-11-23')""")
        self.conn.commit()
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"ready_for_draft")
        with (patch("multi_sales_email_policy.ai_sender_context",
                    return_value=self._test_sender()),
              patch("email_ai_provider.provider_status",
                    return_value={"mode":"codex","effective_model":"synthetic"})):
            result=R.write_ready_one(self.conn,state,
                    author=self._fake_author,
                    create_fn=self._fake_create_draft)
        self.assertTrue(result["created"],result)
        self.assertIsNone(result["old_email_id"])
        old=self.conn.execute(
            "SELECT status,subject,body_text,sent_at "
            "FROM email_outbox WHERE id='EML-HISTORY'").fetchone()
        self.assertEqual(tuple(old),("sent",
            "Actual historical sent subject","Do not modify",
            "2026-11-23 11:00:00"))
        new=self.conn.execute(
            "SELECT status,to_addr,in_reply_to,approved_at,scheduled_at,"
            "sent_at FROM email_outbox WHERE id='EML-NEW-SYN'").fetchone()
        self.assertEqual(tuple(new),("awaiting_approval","buyer@example.test",
                                     None,None,None,None))

    def test_p02_never_selects_person_already_in_an_existing_sent_thread(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-USED","already-contacted@example.test")
        self.qev("bad@example.test")
        self.qev("already-contacted@example.test",status="passed",
                 verdict="valid",safe=True)
        self.conn.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,status,approval_status,
            sent_at,created_at,updated_at)
          VALUES('EML-ALREADY','CUS-SYN','CON-USED',
            'already-contacted@example.test','sent','approved',
            '2026-11-23 11:00:00','2026-11-23','2026-11-23')""")
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"researching")
        self.assertIsNone(state.get("selected_contact_id"))

    def test_p03_research_priority_and_new_buyer_resume_to_review(self):
        import lanjing_procurement_contact_research_service as RESEARCH
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.qev("bad@example.test")
        self._backfill()
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"researching")
        priority=RESEARCH._next_customer(self.conn,R.nowstr())
        self.assertEqual(priority["id"],"CUS-SYN")
        self.contact(
            "CON-NEW","fresh-procurement@example.test",
            source="Agent官网研究:https://sample.example.test/contact",
            role="Procurement Director",verified=True)
        # First recovery pass queues a pending exact-recipient QEV check;
        # no AI text is generated and no QEV provider credit is spent here.
        pending=R.advance_one(self.conn,self._job())
        self.assertEqual(pending["state"],"verifying_email")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM crm_qev_verifications WHERE email=?",
            ("fresh-procurement@example.test",)).fetchone()[0],"queued")
        self.conn.execute(
            """UPDATE crm_qev_verifications SET
                status='passed',verdict='valid',reason='accepted_email',
                safe_to_send=1,accept_all=0,disposable=0,
                checked_at=?,valid_until=? WHERE email=?""",
            ("2026-11-26 10:05:00","2099-01-01 00:00:00",
             "fresh-procurement@example.test"))
        self.conn.commit()
        ready=R.advance_one(self.conn,self._job())
        self.assertEqual(ready["state"],"ready_for_draft")
        self.assertEqual(ready["selected_contact_id"],"CON-NEW")
        with (patch("multi_sales_email_policy.ai_sender_context",
                    return_value=self._test_sender()),
              patch("email_ai_provider.provider_status",
                    return_value={"mode":"codex","effective_model":"synthetic"})):
            result=R.write_ready_one(
                self.conn,ready,author=self._fake_author,
                create_fn=self._fake_create_draft)
        self.assertTrue(result["created"],result)
        self.assertEqual(self._job()["state"],"awaiting_approval")
        email=self.conn.execute(
            "SELECT to_addr,status,approved_at,scheduled_at,sent_at "
            "FROM email_outbox WHERE id='EML-NEW-SYN'").fetchone()
        self.assertEqual(tuple(email),(
            "fresh-procurement@example.test","awaiting_approval",
            None,None,None))

    def test_original_invalid_rechecked_as_valid_stops_stale_replacement(self):
        self.customer()
        self.contact("CON-BAD","bad@example.test")
        self.contact("CON-ALT","buyer@example.test")
        self.qev("bad@example.test")
        self.qev("buyer@example.test",status="passed",
                 verdict="valid",safe=True)
        self._backfill()
        self.conn.execute(
            """UPDATE crm_qev_verifications
               SET status='passed',verdict='valid',safe_to_send=1
               WHERE email='bad@example.test'""")
        state=R.advance_one(self.conn,self._job())
        self.assertEqual(state["state"],"completed")
        self.assertIn("no_longer_current",state["last_reason"])
        self.assertIsNone(state.get("selected_contact_id"))
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM email_outbox").fetchone())


if __name__=="__main__":unittest.main()
