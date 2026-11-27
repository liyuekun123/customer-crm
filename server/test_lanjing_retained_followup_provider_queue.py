"""Synthetic retained follow-up queue: no live Provider, customers or sends."""
import os
import json
import tempfile
import unittest
from unittest.mock import patch

import db
import lanjing_development_followup_service as F
import email_ai_provider as AIP
import email_outbox_service as EOS
import email_reply_builder as ERB


class RetainedFollowupProviderQueueTests(unittest.TestCase):
    def test_writer_failure_stages_are_diagnostic_not_copy_gates(self):
        cases={
            "v3_context_unavailable:KeyError":"context",
            "three-layer factual review: unknown_seller_grade":"fact_review",
            "Provider did not return draft body":"provider_shape",
            "thread subject mismatch":"thread_contract",
            "provider returned no response":"provider_execution",
            "unexpected WriterError":"writer_contract",
        }
        for msg,expected in cases.items():
            with self.subTest(msg=msg):
                self.assertEqual(F._writer_failure_stage(ValueError(msg)),expected)

    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix="retained-followup-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        c=db.get_conn(self.path)
        db.init_db(c)
        for cid in ("CUS-BLOCKED","CUS-READY"):
            c.execute("""INSERT INTO customers(
                id,name,country,status,created_at,updated_at)
                VALUES(?,?,'Germany','已发邮件','now','now')""",
                (cid,cid))
            c.execute("""INSERT INTO contacts(
                id,customer_id,email,verify_result,email_mx,verified_at,is_do_not_send)
                VALUES(?,?,'buyer@synthetic.example','通过',1,'2026-10-26',0)""",
                ("CON-"+cid,cid))
            c.execute("""INSERT INTO tasks(
                id,customer_id,task_type,due_date,kind,priority,status,
                processing_state,is_send,created_at,updated_at)
                VALUES(?,?,?,'2026-10-26 09:00:00','follow_up','A','open',
                'awaiting_sent_followup_review',0,'now','now')""",
                ("TSK-"+cid,cid,F.TYPE))
        c.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,subject,body_text,
            status,approval_status,sent_at,smtp_message_id,created_at,updated_at)
            VALUES('EML-READY','CUS-READY','CON-CUS-READY',
             'buyer@synthetic.example','Synthetic introduction',
             'Verified synthetic first email','sent','approved',
             '2026-10-20 10:00:00','<synthetic-first@example.test>','now','now')""")
        c.commit();c.close()
        patches=[
            patch.object(F.FIRST,"_scope",return_value=None),
            patch.object(F.FIRST,"_facts",
                side_effect=lambda c,cid,*args: (
                    {"id":cid,"name":cid,"country":"Germany","tz":None},
                    {"evidence":[],"company":{}})),
            patch.object(F.FIRST,"_contact_errors",return_value=[]),
            patch.object(F.FIRST,"_restriction_errors",return_value=[]),
            patch.object(F.FIRST,"_active_draft",return_value=False),
            patch.object(F,"_stopped",return_value=False),
            patch.object(F.CADENCE_OWNER,"decision",return_value={"owner":"lanjing"}),
            patch.object(F,"get_conn",side_effect=lambda:db.get_conn(self.path)),
        ]
        for obj in patches:
            obj.start();self.addCleanup(obj.stop)

    def test_oldest_blocked_does_not_starve_ai_and_failed_ai_is_cooled(self):
        with patch.object(F,"_generate_ai_followup",return_value=None) as provider:
            first=F.prepare_due_approval(limit=1,today="2026-10-27 16:30:00")
            second=F.prepare_due_approval(limit=1,today="2026-10-27 16:30:00")
        self.assertEqual(first["scanned"],2)
        self.assertEqual(first["provider_attempts"],1)
        self.assertEqual(first["retry_deferred"],1)
        self.assertEqual(first["blocked"]["no_confirmed_sent"],1)
        self.assertEqual(first["blocked"]["ai_rejection_writer_returned_no_draft"],1)
        self.assertEqual(second["provider_attempts"],0)
        self.assertEqual(provider.call_count,1)
        with db.get_conn(self.path) as c:
            task=c.execute("SELECT next_worker_at,attempt_index FROM tasks "
                           "WHERE id='TSK-CUS-READY'").fetchone()
            self.assertEqual(task["attempt_index"],1)
            self.assertGreater(task["next_worker_at"],"2026-10-27 16:30:00")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'"
            ).fetchone()[0],0)

    def test_full_live_supplier_catalogue_not_six_historical_skus(self):
        live=[{"code":f"AO-{i}","aliases":"[]"} for i in range(1000,1007)]
        live.append({"code":"BP-12","aliases":'["UV-531"]'})
        self.assertEqual(
            F._unsupported_supplier_focus(["AO-1006","UV-531"],live),[])
        self.assertEqual(
            F._unsupported_supplier_focus(["AO-9999"],live),["AO-9999"])
        self.assertEqual(
            F._unsupported_supplier_focus([{"code":"BP-12"}],live),[])

    def test_bounded_drafting_retry_escalates_without_provider_or_send(self):
        with db.get_conn(self.path) as conn:
            for index in range(F.MAX_FAILED_DRAFT_ATTEMPTS):
                task=dict(conn.execute(
                    "SELECT * FROM tasks WHERE id='TSK-CUS-READY'").fetchone())
                F._defer_failed_ai(conn,task,reason_code="writer_exception_WriterError")
            row=conn.execute(
                "SELECT processing_state,attempt_index,next_worker_at FROM tasks "
                "WHERE id='TSK-CUS-READY'").fetchone()
            self.assertEqual(row["processing_state"],"needs_human")
            self.assertEqual(row["attempt_index"],F.MAX_FAILED_DRAFT_ATTEMPTS)
            self.assertIsNone(row["next_worker_at"])
            notice=conn.execute(
                "SELECT kind,is_resolved FROM crm_notifications "
                "WHERE dedupe_key='lanjing-followup-draft-exhausted:TSK-CUS-READY'"
            ).fetchone()
            self.assertEqual(notice["kind"],"followup_draft_retry_exhausted")
            self.assertEqual(notice["is_resolved"],0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status!='sent'"
            ).fetchone()[0],0)

    def test_old_false_gate_gets_exactly_one_audited_policy_retry(self):
        with db.get_conn(self.path) as conn:
            conn.execute(
                """INSERT INTO change_log(entity,entity_id,field,actor,
                   evidence_json,changed_at)
                   VALUES('tasks','TSK-CUS-READY','next_worker_at',
                   'lanjing_followup_draft_worker',
                   '{"reason_code":"unsupported_product"}','2026-11-22 20:00:00')"""
            )
            task=dict(conn.execute(
                "SELECT * FROM tasks WHERE id='TSK-CUS-READY'").fetchone())
            self.assertTrue(F._authorize_one_policy_repair_retry(conn,task))
            self.assertFalse(F._authorize_one_policy_repair_retry(conn,task))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM change_log WHERE "
                "actor='lanjing_followup_policy_recovery'"
            ).fetchone()[0],1)

    def test_historical_overlimit_never_spends_provider_without_repair_proof(self):
        with db.get_conn(self.path) as conn:
            conn.execute(
                "UPDATE tasks SET attempt_index=14,next_worker_at=NULL "
                "WHERE id='TSK-CUS-READY'")
            conn.commit()
        with patch.object(F,"_generate_ai_followup") as writer:
            result=F.prepare_due_approval(limit=1,today="2026-11-23 09:30:00")
        writer.assert_not_called()
        self.assertEqual(result["provider_attempts"],0)
        self.assertEqual(result["blocked"]["retry_exhausted_needs_human"],1)
        with db.get_conn(self.path) as conn:
            task=conn.execute(
                "SELECT processing_state,attempt_index FROM tasks "
                "WHERE id='TSK-CUS-READY'").fetchone()
            self.assertEqual(task["processing_state"],"needs_human")
            self.assertEqual(task["attempt_index"],14)

    def test_identity_draft_rejection_is_audited_with_reason_and_retry(self):
        def blocked_identity(*args,**kwargs):
            kwargs['rejection_info']['reasons']=[
                'previous_sender_not_verified_for_employee']
            return None
        with patch.object(F,'_generate_ai_followup',side_effect=blocked_identity):
            result=F.prepare_due_approval(limit=1,today='2026-10-27 16:30:00')
        self.assertEqual(result['retry_deferred'],1)
        self.assertEqual(result['blocked'][
            'ai_rejection_previous_sender_not_verified_for_employee'],1)
        with db.get_conn(self.path) as conn:
            rows=conn.execute("SELECT reason,evidence_json FROM change_log "
                              "WHERE entity='tasks' AND entity_id='TSK-CUS-READY' "
                              "AND actor='lanjing_followup_draft_worker'").fetchall()
            self.assertEqual(len(rows),1)
            self.assertIn('previous_sender_not_verified_for_employee',rows[0]['reason'])
            self.assertEqual(json.loads(rows[0]['evidence_json'])['reason_code'],
                             'previous_sender_not_verified_for_employee')
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'"
            ).fetchone()[0],0)

    def test_real_provider_mode_is_stored_and_repeat_draft_is_idempotent(self):
        with patch.object(F,"_generate_ai_followup",return_value=(
                    "Synthetic followup",F.LBC.ensure_email_signature(
                    "Dear Buyer, this is a simulated follow-up "
                    "based exclusively on a confirmed email and no invented purchases."))),\
             patch.object(AIP,"provider_status",return_value={"mode":"http"}),\
             patch.object(F.SV,"send_plan",return_value={"email_bj":"2026-10-28 17:00:00"}),\
             patch.object(F.EOS,"compute_content_hash",return_value="synthetic-hash"),\
             patch.object(F.EOS,"signature_payload_consistent",return_value=True),\
             patch.object(F.FIRST,"approval_errors",return_value=[]):
            out=F.prepare_due_approval(limit=1,today="2026-10-27 16:30:00")
            repeat=F.prepare_due_approval(limit=1,today="2026-10-27 16:30:00")
        self.assertEqual(len(out["prepared"]),1)
        self.assertEqual(repeat["prepared"],[])
        with db.get_conn(self.path) as c:
            drafts=c.execute("SELECT * FROM email_outbox "
                             "WHERE status='awaiting_approval'").fetchall()
            self.assertEqual(len(drafts),1)
            self.assertEqual(drafts[0]["ai_provider"],"http")
            self.assertEqual(drafts[0]["in_reply_to"],"<synthetic-first@example.test>")
            self.assertEqual(json.loads(drafts[0]["references_json"]),
                             ["<synthetic-first@example.test>"])
            self.assertIn("Verified synthetic first email",drafts[0]["body_text"])
            self.assertIn("Original Message",drafts[0]["body_text"])
            self.assertIn('<blockquote',drafts[0]["body_html"])
            self.assertIn('<blockquote',drafts[0]["body_html"])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE status='sent'"
            ).fetchone()[0],1)

    def test_existing_header_only_followup_recovers_original_without_mutating_authored_text(self):
        initial="Dear Buyer,\n\nPlease review our offer.\n\nBest regards,\nAlex Li"
        branded_html="<p>Dear Buyer,</p><p>Please review our offer.</p><p>Best regards,</p><b>Lanjing original signature</b>"
        m={
            "to_addr":"buyer@synthetic.example","cc":"","subject":"Re: Synthetic introduction",
            "body_text":initial,"body_html":branded_html,"attachments_json":"[]",
            "send_at_beijing":"2026-11-02 17:00",
            "in_reply_to":"<synthetic-first@example.test>",
            "references_json":'["<synthetic-first@example.test>"]',
        }
        with db.get_conn(self.path) as c:
            c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,contact_id,task_id,to_addr,cc,subject,
                   body_text,body_html,attachments_json,send_at_beijing,
                   in_reply_to,references_json,content_hash,status,approval_status,
                   created_at,updated_at)
                   VALUES('EML-FOLLOW','CUS-READY','CON-CUS-READY',
                          'TSK-CUS-READY',?,?,?,?,?,?,?,?,?,
                          ?,'awaiting_approval','awaiting_approval','now','now')""",
                (*(m[k] for k in ("to_addr","cc","subject","body_text",
                                 "body_html","attachments_json","send_at_beijing",
                                 "in_reply_to","references_json")),
                 EOS.compute_content_hash(m)),
            )
            c.commit()
            before=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-FOLLOW'").fetchone())
            first=F.reconcile_missing_cadence_quotes(c)
            self.assertEqual(first["items"],["EML-FOLLOW"])
            row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-FOLLOW'").fetchone())
            parent=F.THREAD._linked_outbound_thread_parent(
                c,dict(c.execute("SELECT * FROM tasks WHERE id='TSK-CUS-READY'").fetchone()),
                dict(c.execute("SELECT * FROM contacts WHERE id='CON-CUS-READY'").fetchone()))
            self.assertTrue(ERB.has_matching_parent_quote(row["body_text"],row["body_html"],parent))
            self.assertTrue(row["body_text"].startswith(initial))
            self.assertTrue(row["body_html"].startswith(branded_html))
            self.assertEqual(row["in_reply_to"],before["in_reply_to"])
            self.assertEqual(row["references_json"],before["references_json"])
            self.assertEqual(row["send_at_beijing"],before["send_at_beijing"])
            self.assertEqual(row["status"],"awaiting_approval")
            self.assertEqual(row["approval_status"],"awaiting_approval")
            self.assertIsNone(row["approved_at"])
            self.assertIsNone(row["sent_at"])
            self.assertEqual(row["content_hash"],EOS.compute_content_hash(row))
            self.assertEqual(F.reconcile_missing_cadence_quotes(c)["repaired"],0)
            self.assertEqual(EOS.mcp_payload(row)["in_reply_to"],row["in_reply_to"])

    def test_never_append_an_unrelated_or_approved_cadence_thread(self):
        for wrong in ("<not-a-sent-mail@example.test>","<synthetic-first@example.test>"):
            with self.subTest(wrong=wrong):
                m={
                    "to_addr":"buyer@synthetic.example","cc":"",
                    "subject":"Re: Synthetic introduction",
                    "body_text":"Please check the prior email.","body_html":"<p>Please check the prior email.</p>",
                    "attachments_json":"[]","send_at_beijing":"2026-11-02 17:00",
                    "in_reply_to":wrong,"references_json":json.dumps([wrong]),
                }
                approval=("approved" if wrong.startswith("<synthetic") else "awaiting_approval")
                with db.get_conn(self.path) as c:
                    c.execute(
                        """INSERT INTO email_outbox(
                          id,customer_id,contact_id,task_id,to_addr,cc,subject,
                          body_text,body_html,attachments_json,send_at_beijing,
                          in_reply_to,references_json,content_hash,status,approval_status,
                          approved_at,created_at,updated_at)
                          VALUES('EML-SAFE','CUS-READY','CON-CUS-READY',
                            'TSK-CUS-READY',?,?,?,?,?,?,?,?,?,?,'awaiting_approval',?,
                            ?,'now','now')""",
                        (*(m[k] for k in ("to_addr","cc","subject","body_text","body_html",
                                          "attachments_json","send_at_beijing","in_reply_to",
                                          "references_json")),
                         EOS.compute_content_hash(m),approval,
                         "2026-10-28" if approval=="approved" else None),
                    )
                    c.commit()
                    before=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-SAFE'").fetchone())
                    self.assertEqual(F.reconcile_missing_cadence_quotes(c)["repaired"],0)
                    self.assertEqual(dict(c.execute(
                        "SELECT * FROM email_outbox WHERE id='EML-SAFE'").fetchone()),before)
                    c.execute("DELETE FROM email_outbox WHERE id='EML-SAFE'")
                    c.commit()


if __name__=="__main__":
    unittest.main()
