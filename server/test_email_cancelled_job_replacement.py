"""A cancelled durable Email MCP external ID can NEVER be reused or auto-sent."""
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import email_cancelled_job_replacement as R
import email_outbox_service as EOS
import luoke_business_context as LBC


class CancelledJobReplacementTests(unittest.TestCase):
    def test_quoted_followup_rebuild_uses_followup_provider_and_thread(self):
        """A cancelled quote followup cannot become a cold introduction."""
        import email_ai_provider as AIP
        import email_followup_service as FUP
        import lanjing_initial_outreach_service as FIRST
        self.conn.execute(
            "UPDATE tasks SET task_type='opportunity_follow_quote_sample'"
            " WHERE id='TSK-R'")
        self.conn.commit()
        updated=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-0004'").fetchone())
        parent={
            "id":"EML-SENT","smtp_message_id":"<quote-sent@example.invalid>",
            "subject":"Synthetic verified four-grade quotation",
            "body_text":"Actual quotation for four stabilizer grades",
            "body_html":"","to_addr":"buyer@example.com",
            "sent_at":"2026-10-23 14:00:00","references_json":"[]",
        }
        composed={
            "subject":"Re: Synthetic verified four-grade quotation",
            "body":("Dear Buyer,\n\nI hope you are having a good week. "
                    "I am following up on my October 23 quotation for "
                    "UV-234, UV-P, HALS-944, and HALS-770. "
                    "Have you had a chance to review the prices? "
                    "I would be happy to hear your thoughts and plans."),
            "parent":parent,"provider_audit":{"audit_id":"SYN-TEST"},
            "context_hash":"synthetic-new-followup-context",
        }
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"),\
             patch.object(FIRST,"_facts",return_value=({"id":"CUS-R"},{})),\
             patch.object(FIRST,"_contact_errors",return_value=[]),\
             patch.object(FIRST,"_restriction_errors",return_value=[]),\
             patch.object(FIRST,"approval_errors",return_value=[]),\
             patch.object(EOS,"outbound_closing_errors",return_value=[]),\
             patch.object(EOS,"signature_payload_consistent",return_value=True),\
             patch.object(AIP,"MODE","codex"),\
             patch.object(AIP,"current_model",return_value="fake-model"),\
             patch.object(FUP,"compose_quotation_replacement",
                          return_value=composed) as specialized,\
             patch("lanjing_verified_research_outreach_service._ai_first_touch_copy") as first:
            result=R.rebuild(self.conn,updated,self.durable)
        self.conn.commit()
        specialized.assert_called_once()
        first.assert_not_called()
        email=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(result["new_id"],)
        ).fetchone())
        self.assertEqual(email["ai_prompt_version"],AIP.FOLLOWUP_PROMPT_VERSION)
        self.assertEqual(email["ai_context_hash"],composed["context_hash"])
        self.assertEqual(email["in_reply_to"],parent["smtp_message_id"])
        self.assertIn("Original Message",email["body_text"])
        self.assertIn("UV-234",email["body_text"])
        self.assertNotIn("We supply polymer additives from China",email["body_text"])
        self.assertEqual(email["approval_status"],"awaiting_approval")
        self.assertIsNone(email["sent_at"])
        self.assertTrue(EOS.compute_content_hash(email)==email["content_hash"])

    def test_wrong_stage_unapproved_replacement_is_retired_without_sending(self):
        self.conn.execute(
            "UPDATE tasks SET task_type='opportunity_follow_quote_sample',"
            "processing_state='awaiting_approval'"
            " WHERE id='TSK-R'")
        self.conn.execute(
            "UPDATE email_outbox SET status='cancelled',"
            "ai_prompt_version='customer-followup-v2-personalized' WHERE id='EML-0004'")
        self.conn.commit()
        bad=dict(self.old)
        bad.update({
            "id":"EML-NEW","status":"awaiting_approval",
            "approval_status":"awaiting_approval",
            "ai_prompt_version":"initial-outreach-v2-honest-category-intro",
            "ai_metadata_json":'{"supersedes_email_id":"EML-0004"}',
            "created_at":"2026-10-28 10:40:00",
            "updated_at":"2026-10-28 10:40:00",
        })
        bad["content_hash"]=EOS.compute_content_hash(bad)
        self.conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                body_html,attachments_json,references_json,send_at_beijing,content_hash,
                status,approval_status,ai_prompt_version,ai_metadata_json,
                created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            tuple(bad.get(k) for k in (
                "id","customer_id","contact_id","task_id","to_addr",
                "subject","body_text","body_html","attachments_json",
                "references_json","send_at_beijing","content_hash","status","approval_status",
                "ai_prompt_version","ai_metadata_json","created_at","updated_at")),
        )
        self.conn.commit()
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"):
            self.assertTrue(EOS.task_purpose_errors(self.conn,bad))
            outcome=R.reconcile_wrong_stage_replacements(self.conn)
        self.conn.commit()
        self.assertEqual(outcome["retired"],1)
        mail=self.conn.execute(
            "SELECT status,approval_status,sent_at FROM email_outbox WHERE id='EML-NEW'"
        ).fetchone()
        self.assertEqual(mail["status"],"cancelled")
        self.assertEqual(mail["approval_status"],"revoked")
        self.assertIsNone(mail["sent_at"])
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-R'"
        ).fetchone()[0],"idle")
        self.assertEqual(R.reconcile_wrong_stage_replacements(self.conn)["retired"],0)

    def test_all_sellable_grade_styles_are_preserved_in_original_order(self):
        catalog={code:code for code in (
            "AO-1010","AO-168","DBDPE","BDP","HALS-944","UV-531","SEED"
        )}
        source=("We can discuss AO-1010, AO-168, DBDPE. "
                "Separately BDP, HALS-944, UV-531 and SEED.")
        self.assertEqual(
            R.source_order_sellable_codes(source,catalog),
            ["AO-1010","AO-168","DBDPE"],
        )
        self.assertEqual(
            R.source_order_sellable_codes("BDP, SEED, UV-531",catalog),
            ["BDP","SEED","UV-531"],
        )

    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="email-cancelled-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        stamp=db.now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,status,country,tz,created_at,updated_at) "
            "VALUES('CUS-R','Replacement','待开发','India','Asia/Kolkata',?,?)",
            (stamp,stamp),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email) "
            "VALUES('CON-R','CUS-R','Buyer','buyer@example.com')"
        )
        self.conn.execute(
            "INSERT INTO tasks(id,customer_id,action,status,kind,created_at,updated_at) "
            "VALUES('TSK-R','CUS-R','Review','open','action',?,?)",
            (stamp,stamp),
        )
        self.old={
            "id":"EML-0004","customer_id":"CUS-R","contact_id":"CON-R",
            "task_id":"TSK-R","to_addr":"buyer@example.com",
            "subject":"Question","body_text":"Dear Buyer,\n\nBest regards,\n\nExample signature",
            "body_html":"Dear Buyer,<br><br>Best regards,<br><br>Example signature",
            "attachments_json":"[]","send_at_beijing":"2099-01-01 09:00",
            "references_json":"[]","status":"approved",
            "approval_status":"approved","ai_metadata_json":"{}",
        }
        self.old["content_hash"]=EOS.compute_content_hash(self.old)
        self.conn.execute(
            """INSERT INTO email_outbox
               (id,customer_id,contact_id,task_id,to_addr,subject,body_text,body_html,
                attachments_json,references_json,send_at_beijing,status,approval_status,
                content_hash,approved_content_hash,created_at,updated_at,ai_metadata_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (self.old["id"],self.old["customer_id"],self.old["contact_id"],
             self.old["task_id"],self.old["to_addr"],self.old["subject"],
             self.old["body_text"],self.old["body_html"],"[]","[]",
             self.old["send_at_beijing"],"approved","approved",
             self.old["content_hash"],self.old["content_hash"],
             stamp,stamp,"{}"),
        )
        self.conn.commit()
        self.old=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-0004'").fetchone())
        self.durable={
            "external_id":"EML-0004","mode":"scheduled",
            "status":"cancelled","to_addr":"buyer@example.com",
            "smtp_message_id":None,"smtp_status":None,"sent_at":None,
            "last_attempt_at":None,"retry_count":0,
        }

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_cancelled_old_id_creates_new_unapproved_draft_once(self):
        with patch.object(LBC,"PUBLIC_BRAND","luoke"):
            result=R.rebuild(self.conn,self.old,self.durable)
            self.conn.commit()
            self.assertNotEqual(result["old_id"],result["new_id"])
            new=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(result["new_id"],)
            ).fetchone())
            self.assertEqual(new["status"],"awaiting_approval")
            self.assertEqual(new["approval_status"],"awaiting_approval")
            self.assertIsNone(new["approved_content_hash"])
            self.assertIsNone(new["smtp_message_id"])
            self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
            history=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-0004'"
            ).fetchone())
            self.assertEqual(history["status"],"cancelled")
            self.assertEqual(history["approval_status"],"revoked")
            self.assertTrue(R.rebuild(self.conn,history,self.durable)["already_exists"])
            self.conn.execute(
                "UPDATE email_outbox SET status='sent',smtp_status='sent',"
                "sent_at='2026-10-22 15:05:09' WHERE id=?",
                (result["new_id"],)
            )
            existing=R.rebuild(self.conn,history,self.durable)
            self.assertTrue(existing["already_exists"])
            self.assertEqual(existing["status"],"sent")
            self.assertTrue(existing["sent"])
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-R'"
            ).fetchone()[0],2)

    def _cancelled_scheduled_fixture(self):
        self.conn.execute(
            """UPDATE email_outbox SET
                 status='cancelled',approval_status='revoked',
                 approved_content_hash=NULL,email_mcp_msgid='MCP-ORIGINAL',
                 cc='iris@example.com',
                 attachments_json='["/synthetic/safety-sheet.pdf"]',
                 in_reply_to='<original-thread@example.com>',
                 references_json='["<earlier@example.com>"]'
               WHERE id='EML-0004'"""
        )
        current=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-0004'").fetchone())
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-0004'",
                          (EOS.compute_content_hash(current),))
        self.conn.commit()
        return dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-0004'").fetchone())

    def test_cancelled_schedule_returns_exact_copy_without_ai_or_approval(self):
        original=self._cancelled_scheduled_fixture()
        with patch("email_ai_provider.generate",side_effect=AssertionError("AI MUST NOT RUN"),create=True):
            result=R.restore_cancelled_schedule_for_review(
                self.conn,original,self.durable)
        self.conn.commit()
        self.assertNotEqual(result["new_id"],original["id"])
        self.assertEqual(result["strategy"],"exact_original_copy_for_review")
        new=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(result["new_id"],)
        ).fetchone())
        for key in ("customer_id","contact_id","task_id","to_addr","cc",
                    "subject","body_text","body_html","attachments_json",
                    "in_reply_to","references_json","send_at_beijing"):
            self.assertEqual(new[key],original[key],key)
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        for key in ("approved_content_hash","approved_at","approved_by",
                    "email_mcp_msgid","smtp_message_id","sent_at","crm_event_id",
                    "scheduled_at"):
            self.assertIsNone(new[key],key)
        self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-0004'"
        ).fetchone()[0],"cancelled")
        again=R.restore_cancelled_schedule_for_review(self.conn,original,self.durable)
        self.assertTrue(again["already_exists"])
        self.assertEqual(again["new_id"],result["new_id"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_cancelled_schedule_restore_fails_closed_on_uncertain_smtp(self):
        original=self._cancelled_scheduled_fixture()
        for updated in (
            {"status":"scheduled"},
            {"last_attempt_at":"2026-10-28 12:00:00"},
            {"smtp_message_id":"<already-attempted@example.com>"},
            {"to_addr":"another@example.com"},
            {"mode":"immediate"},
        ):
            with self.assertRaises(ValueError):
                R.restore_cancelled_schedule_for_review(
                    self.conn,original,{**self.durable,**updated})
            self.conn.rollback()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_cancelled_schedule_expired_time_requires_new_approval_and_time(self):
        original=self._cancelled_scheduled_fixture()
        self.conn.execute(
            "UPDATE email_outbox SET send_at_beijing='2026-10-25 08:00' WHERE id=?",
            (original["id"],))
        original=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(original["id"],)
        ).fetchone())
        self.conn.execute(
            "UPDATE email_outbox SET content_hash=? WHERE id=?",
            (EOS.compute_content_hash(original),original["id"]))
        self.conn.commit()
        original=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(original["id"],)
        ).fetchone())
        result=R.restore_cancelled_schedule_for_review(self.conn,original,self.durable)
        restored=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(result["new_id"],)
        ).fetchone())
        self.assertIsNone(restored["send_at_beijing"])
        self.assertIsNone(restored["send_at_utc"])
        self.assertEqual(restored["approval_status"],"awaiting_approval")

    def test_restore_cancelled_review_api_is_idempotent_and_uses_broker_proof(self):
        import router_email as RE
        from fastapi import HTTPException
        self._cancelled_scheduled_fixture()
        with patch.object(RE,"get_conn",side_effect=lambda: db.get_conn(self.path)), \
             patch.object(RE.EMC,"job",return_value=self.durable) as verified:
            first=RE.restore_cancelled_email_for_review(
                "EML-0004",RE.EmailCollisionResolveIn(reason="keep original"))
            second=RE.restore_cancelled_email_for_review(
                "EML-0004",RE.EmailCollisionResolveIn(reason="retry"))
        self.assertTrue(first["ok"])
        self.assertEqual(first["new_id"],second["new_id"])
        self.assertTrue(second["already_exists"])
        self.assertEqual(first["item"]["status"],"awaiting_approval")
        self.assertEqual(first["item"]["approval_status"],"awaiting_approval")
        self.assertGreaterEqual(verified.call_count,2)
        with patch.object(RE,"get_conn",side_effect=lambda: db.get_conn(self.path)), \
             patch.object(RE.EMC,"job",return_value={
                 **self.durable,"last_attempt_at":"2026-10-28 18:01:01"}):
            with self.assertRaises(HTTPException) as ctx:
                RE.restore_cancelled_email_for_review(
                    "EML-0004",RE.EmailCollisionResolveIn())
        self.assertEqual(ctx.exception.status_code,409)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def _schedule_for_cancel_route(self):
        self.conn.execute("""UPDATE email_outbox SET
            status='scheduled',approval_status='approved',
            email_mcp_msgid='MCP-ORIGINAL',scheduled_at='2026-10-28 08:00:00'
            WHERE id='EML-0004'""")
        self.conn.commit()

    def test_cancel_route_seals_broker_id_and_atomically_restores_new_review(self):
        import router_email as RE
        self._schedule_for_cancel_route()
        pending={**self.durable,"status":"scheduled"}
        with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)),\
             patch.object(RE.SALES_EMAIL_DISPATCH,"job",
                          side_effect=[pending,self.durable,self.durable]) as job,\
             patch.object(RE.SALES_EMAIL_DISPATCH,"health") as health,\
             patch.object(RE.SALES_EMAIL_DISPATCH,"cancel",
                          return_value={"status":"cancelled"}) as cancel,\
             patch("email_ai_provider.generate",
                   side_effect=AssertionError("AI must never run"),create=True):
            first=RE.cancel_scheduled_email("EML-0004",
                                           RE.EmailCancelScheduleIn(reason="synthetic"))
            second=RE.cancel_scheduled_email("EML-0004",
                                            RE.EmailCancelScheduleIn(reason="synthetic retry"))
        self.assertTrue(first["ok"])
        self.assertEqual(first["status"],"awaiting_approval")
        self.assertNotEqual(first["new_id"],"EML-0004")
        self.assertTrue(second["already_exists"])
        self.assertEqual(first["new_id"],second["new_id"])
        cancel.assert_called_once()
        health.assert_called_once()
        self.assertEqual(job.call_count,3)
        old=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-0004'").fetchone())
        new=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(first["new_id"],)).fetchone())
        self.assertEqual(old["status"],"cancelled")
        self.assertEqual(old["approval_status"],"revoked")
        self.assertEqual(old["email_mcp_msgid"],"MCP-ORIGINAL")
        self.assertEqual(old["scheduled_at"],"2026-10-28 08:00:00")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertIsNone(new["approved_content_hash"])
        self.assertIsNone(new["email_mcp_msgid"])
        self.assertIsNone(new["scheduled_at"])
        self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
        for name in ("subject","to_addr","cc","body_text","body_html",
                     "attachments_json","references_json","in_reply_to"):
            self.assertEqual(old[name],new[name],name)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)
        self.assertFalse(first["sent"])

    def test_cancel_route_broker_unknown_or_attempted_never_makes_review(self):
        import router_email as RE
        from fastapi import HTTPException
        self._schedule_for_cancel_route()
        for result in (
            {**self.durable,"status":"sending"},
            {**self.durable,"status":"cancelled",
             "last_attempt_at":"2026-10-28 08:01:01"},
            {**self.durable,"status":"cancelled",
             "smtp_message_id":"<already-attempted@example.test>"},
            {**self.durable,"status":"cancelled","mode":"immediate"},
        ):
            with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)),\
                 patch.object(RE.SALES_EMAIL_DISPATCH,"job",return_value=result),\
                 patch.object(RE.SALES_EMAIL_DISPATCH,"cancel") as cancel:
                with self.assertRaises(HTTPException):
                    RE.cancel_scheduled_email("EML-0004",RE.EmailCancelScheduleIn())
                cancel.assert_not_called()
            self.assertEqual(self.conn.execute(
                "SELECT status FROM email_outbox WHERE id='EML-0004'").fetchone()[0],
                "scheduled")
            self.assertEqual(self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_cancel_route_remote_success_local_failure_is_retryable_without_recancel(self):
        import router_email as RE
        from fastapi import HTTPException
        self._schedule_for_cancel_route()
        pending={**self.durable,"status":"scheduled"}
        # Remote cancellation succeeded, but local transaction fails before
        # commit. A second request reads cancelled from broker, then repairs.
        attempts=[]
        real_restore=R.restore_cancelled_schedule_for_review
        def flaky_restore(*args,**kwargs):
            attempts.append(1)
            if len(attempts)==1:
                raise ValueError("synthetic disk failure")
            return real_restore(*args,**kwargs)
        with patch.object(RE,"get_conn",side_effect=lambda:db.get_conn(self.path)),\
             patch.object(RE.SALES_EMAIL_DISPATCH,"job",
                          side_effect=[pending,self.durable,self.durable]),\
             patch.object(RE.SALES_EMAIL_DISPATCH,"health"),\
             patch.object(RE.SALES_EMAIL_DISPATCH,"cancel",
                          return_value={"status":"cancelled"}) as cancel,\
             patch.object(RE.ECJR,"restore_cancelled_schedule_for_review",
                          side_effect=flaky_restore) as restore:
            with self.assertRaises(ValueError):
                RE.cancel_scheduled_email("EML-0004",RE.EmailCancelScheduleIn())
            self.assertEqual(self.conn.execute(
                "SELECT status FROM email_outbox WHERE id='EML-0004'").fetchone()[0],
                "scheduled")
            result=RE.cancel_scheduled_email("EML-0004",RE.EmailCancelScheduleIn())
            self.assertEqual(result["status"],"awaiting_approval")
            self.assertEqual(restore.call_count,2)
            cancel.assert_called_once()
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_cancelled_unattempted_immediate_presend_retry_is_replaceable(self):
        old=dict(self.old,status="cancelled",
                 delivery_status="smtp_presend_retry_pending")
        broker={**self.durable,"mode":"immediate","retry_count":1}
        self.assertTrue(R.broker_proves_never_attempted(old,broker))
        self.assertFalse(R.broker_proves_never_attempted(
            {**old,"delivery_status":None},broker))
        self.assertFalse(R.broker_proves_never_attempted(
            old,{**broker,"last_attempt_at":"2026-10-22 17:30:00"}))
        self.assertFalse(R.broker_proves_never_attempted(
            old,{**broker,"retry_count":2}))

    def test_unconfirmed_or_attempted_send_fails_closed(self):
        for changed in ({"status":"failed"},{"status":"sending"},
                        {"sent_at":"2026-10-22"},
                        {"last_attempt_at":"2026-10-22 11:30"},
                        {"smtp_message_id":"<attempt@example.com>"},
                        {"to_addr":"another@example.com"}):
            broker={**self.durable,**changed}
            self.assertFalse(R.broker_proves_never_attempted(self.old,broker))
            with self.assertRaises(ValueError):
                R.rebuild(self.conn,self.old,broker)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_email_already_sent_cannot_be_rebuilt(self):
        sent={**self.old,"sent_at":"2026-10-22 11:30:01","status":"sent"}
        self.assertFalse(R.broker_proves_never_attempted(sent,self.durable))
        with self.assertRaises(ValueError):
            R.rebuild(self.conn,sent,self.durable)

    def presend_case(self):
        error="SMTP pre-send connection/login failed: Connection unexpectedly closed"
        mid="<preconstructed-only@lanjingchemical.com>"
        self.conn.execute(
            """UPDATE email_outbox SET status='failed',smtp_status='failed',
               archive_status='not_attempted',error=?,smtp_message_id=?
               WHERE id=?""",
            (error,mid,self.old["id"]),
        )
        row=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(self.old["id"],)
        ).fetchone())
        job={
            "external_id":row["id"],"mode":"immediate",
            "status":"failed","smtp_status":"failed","archive_status":"not_attempted",
            "to_addr":row["to_addr"],"smtp_message_id":mid,
            "error":error,"last_attempt_at":None,"retry_count":0,"sent_at":None,
        }
        sent_query={"ok":True,"status":"history_search","folder":"Sent",
                    "total_matches":0}
        return row,job,sent_query

    def test_presend_error_can_be_replaced_without_reusing_frozen_email_id(self):
        old,job,sent_query=self.presend_case()
        self.assertTrue(R.broker_proves_presend_failure(old,job))
        self.assertTrue(R.presend_absence_corroborated(old,job,sent_query,sent_query))
        with patch.object(LBC,"PUBLIC_BRAND","luoke"):
            result=R.rebuild(self.conn,old,job)
        self.conn.commit()
        self.assertEqual(result["recovery_kind"],"pre_send_connection_failure")
        self.assertFalse(result["sent"])
        self.assertFalse(result["approved"])
        updated=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(old["id"],)
        ).fetchone())
        new=dict(self.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(result["new_id"],)
        ).fetchone())
        self.assertEqual(updated["status"],"cancelled")
        self.assertEqual(updated["smtp_status"],"failed")
        self.assertEqual(updated["smtp_message_id"],old["smtp_message_id"])
        self.assertIn("发送前连接/登录失败",updated["error"])
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertEqual(new["approval_status"],"awaiting_approval")
        self.assertIsNone(new["approved_content_hash"])
        self.assertIsNone(new["smtp_message_id"])
        self.assertIsNone(new["email_mcp_msgid"])
        self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-R'"
        ).fetchone()[0],2)

    def test_presend_path_refuses_smtp_attempt_or_ambiguous_data_failure(self):
        old,job,sent_query=self.presend_case()
        for changed in (
            {"last_attempt_at":"2026-10-22 16:14:23"},
            {"status":"sent"},{"mode":"scheduled"},{"smtp_status":"sent"},
            {"error":"Connection unexpectedly closed: The read operation timed out"},
            {"to_addr":"another@buyer.example"},
            {"smtp_message_id":"<another@lanjingchemical.com>"},
        ):
            remote={**job,**changed}
            self.assertFalse(R.broker_proves_presend_failure(old,remote))
            with self.assertRaises(ValueError):
                R.rebuild(self.conn,old,remote)
        sent_query["total_matches"]=1
        self.assertFalse(R.presend_absence_corroborated(old,job,sent_query,sent_query))
        sent_query["total_matches"]=0
        sent_query["ok"]=False
        self.assertFalse(R.presend_absence_corroborated(old,job,sent_query,sent_query))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

    def test_lanjing_ai_replacement_runs_unlocked_and_rejects_race(self):
        """A simultaneous SMTP status update must win over an old AI draft."""
        import email_ai_provider as AIP
        import lanjing_initial_outreach_service as FIRST

        def simultaneous_status_update(*_args,**_kwargs):
            self.assertFalse(self.conn.in_transaction)
            concurrent=db.get_conn(self.path)
            try:
                concurrent.execute("UPDATE email_outbox SET status='sent' WHERE id=?",
                                   (self.old["id"],))
                concurrent.commit()
            finally:
                concurrent.close()
            return ("Safe AI subject",
                    "Dear Buyer,\n\nAn independent Lanjing introduction "
                    "for your industrial polymer materials.\n\nBest regards,",
                    "ai_provider")

        with patch.object(LBC,"PUBLIC_BRAND","lanjing"),\
             patch.object(FIRST,"_facts",return_value=(
                 {"id":"CUS-R","name":"Replacement","country":"India"},{
                     "evidence":[]})),\
             patch.object(FIRST,"_restriction_errors",return_value=[]),\
             patch.object(FIRST,"_contact_errors",return_value=[]),\
             patch.object(FIRST,"approval_errors",return_value=[]),\
             patch.object(EOS,"signature_payload_consistent",return_value=True),\
             patch.object(EOS,"outbound_closing_errors",return_value=[]),\
             patch.object(AIP,"MODE","codex"),\
             patch.object(AIP,"current_model",return_value="offline"),\
             patch("lanjing_verified_research_outreach_service._ai_first_touch_copy",
                   side_effect=simultaneous_status_update):
            with self.assertRaisesRegex(ValueError,"状态"):
                R.rebuild(self.conn,self.old,self.durable)
        self.conn.rollback()
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id=?",
            (self.old["id"],)).fetchone()[0],"sent")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],1)

if __name__ == "__main__":
    unittest.main()
