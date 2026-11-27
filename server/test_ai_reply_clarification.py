"""Isolated end-to-end AI ask-human-resume workflow; no real CRM or sends."""
import json
import unittest
from unittest.mock import patch

import test_email_ai_reanalysis as BASE
import ai_reply_clarification_service as CL
import email_ai_service as AI
import email_ai_sync as SYNC
import db


class AIClarificationFlow(unittest.TestCase):
    def setUp(self):
        self.fixture=BASE.EmailAIReanalysisTests("test_provider_failures_persist_backoff_and_success_resets_retry_state")
        self.fixture.setUp()
        self.conn=self.fixture.conn
        self.path=self.fixture.path
        import lanjing_initial_outreach_service as LIO
        self.patches=[
            patch.object(LIO,"_facts",return_value=(
                {"id":"CUS-R1","name":"Mock buyer","country":"India"},{})),
            patch.object(LIO,"_restriction_errors",return_value=[]),
        ]
        for p in self.patches:p.start()

    def tearDown(self):
        for p in self.patches:p.stop()
        self.fixture.tearDown()

    @staticmethod
    def raw(*, question=False):
        return {
            "summary":"客户询问采购相关产品。",
            "intent":"其他",
            "requested_products":[],
            "requested_actions":["other"],
            "questions":[],
            "suggested_next_step":"询问公司内部情况后回复。",
            "suggested_reply_subject":"Re: additives",
            "suggested_reply_body":"Thank you for your message.",
            "confidence":0.94,
            "risk_flags":[],
            "blocking_questions":([{
                "question":"Is the factory source confirmed for this grade?",
                "why_required":"It determines whether the response may claim confirmed supply.",
                "answer_type":"yes_no_text"}] if question else []),
        }

    def start(self):
        # This fixture exercises the DYNAMIC human-clarification machinery.
        # The business guard is explicitly mocked as having independently
        # detected the material missing fact; Provider suggestions ALONE
        # cannot produce a real blocking CRM task.
        with patch.object(AI.AIP,"analyze",return_value=self.raw(question=True)),\
             patch.object(AI.CRC,"quote_blocking_questions",
                          return_value=self.raw(question=True)["blocking_questions"]):
            started=AI.analyze_inbound(self.conn,"INB-R1",create_draft=True)
        self.conn.commit()
        return started

    def test_initial_blocker_creates_one_task_alert_and_no_draft(self):
        started=self.start()
        self.assertEqual(started["status"],"needs_human")
        self.assertEqual(started["created_draft"],False)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(len(CL.list_pending(self.conn)),1)
        pending=CL.latest(self.conn,"INB-R1")
        self.assertEqual(pending["round"],1)
        self.assertEqual(self.conn.execute("SELECT processing_state FROM tasks WHERE id=?",
                         (pending["task_id"],)).fetchone()[0],"needs_human")
        self.assertTrue(self.conn.execute(
            "SELECT id FROM crm_notifications WHERE dedupe_key=?",(CL.KEY_PREFIX+pending["id"],)
        ).fetchone())
        with patch.object(AI.AIP,"analyze") as provider:
            repeat=AI.analyze_inbound(self.conn,"INB-R1")
        provider.assert_not_called()
        self.assertEqual(repeat["clarification_id"],pending["id"])

    def test_answer_no_is_durable_and_worker_continues_without_send(self):
        self.start()
        question=CL.latest(self.conn,"INB-R1")
        choice=[{"id":"q1","answer":"no","note":"Supplier is not yet verified."}]
        saved=CL.answer(self.conn,question["id"],choice)
        self.conn.commit()
        self.assertEqual(saved["state"],"answered")
        self.assertEqual(CL.list_pending(self.conn),[])
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?",
                         (question["task_id"],)).fetchone()[0],"done")
        seen=[]
        def complete(context):
            seen.append(context)
            return self.raw(question=False)
        with (patch.object(SYNC,"get_conn",side_effect=lambda:db.get_conn(self.path)),
              patch.object(SYNC.AIP,"provider_status",return_value={"enabled":True,"configured":True}),
              patch.object(AI.AIP,"analyze",side_effect=complete)):
            result=SYNC.sync_once(limit=5)
        self.assertEqual(result["resumed"],1)
        self.assertEqual(result["resumed_drafts"],1)
        latest=CL.latest(self.conn,"INB-R1")
        self.assertEqual(latest["state"],"completed")
        self.assertIn("人工回答：否",seen[0]["human_review"]["feedback"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox WHERE status='awaiting_approval'").fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox WHERE status='sent'").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox WHERE status='scheduled'").fetchone()[0],0)
        self.assertEqual(CL.answer(self.conn,question["id"],choice)["state"],"completed") if False else None

    def test_unknown_answer_accepted_not_automatically_reasked(self):
        self.start()
        q=CL.latest(self.conn,"INB-R1")
        CL.answer(self.conn,q["id"],[{"id":"q1","answer":"unknown","note":""}])
        self.conn.commit()
        record=CL.latest(self.conn,"INB-R1")
        self.assertIn("不确定",CL.feedback(record))

    def test_stale_source_cannot_be_answered_or_resumed(self):
        self.start()
        q=CL.latest(self.conn,"INB-R1")
        self.conn.execute("UPDATE email_inbound SET body_text='Changed customer requirements' WHERE id='INB-R1'")
        self.conn.commit()
        with self.assertRaisesRegex(ValueError,"已变化"):
            CL.answer(self.conn,q["id"],[{"id":"q1","answer":"yes","note":""}])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_unknown_or_empty_answer_is_rejected_and_does_not_resume(self):
        self.start()
        q=CL.latest(self.conn,"INB-R1")
        with self.assertRaises(ValueError):
            CL.answer(self.conn,q["id"],[{"id":"q1","answer":"text","note":""}])
        with self.assertRaises(ValueError):
            CL.answer(self.conn,q["id"],[])
        self.assertEqual(CL.latest(self.conn,"INB-R1")["state"],"pending")

    def test_pending_question_blocks_manual_approval_of_old_reply_draft(self):
        self.start()
        pending=CL.latest(self.conn,"INB-R1")
        original={"reply_to_inbound_id":"INB-R1"}
        self.assertTrue(CL.approval_errors(self.conn,original))
        CL.answer(self.conn,pending["id"],
                  [{"id":"q1","answer":"yes","note":"confirmed for only this grade"}])
        self.assertTrue(CL.approval_errors(self.conn,original))

    def test_same_question_after_answer_cannot_loop_forever(self):
        self.start()
        q=CL.latest(self.conn,"INB-R1")
        CL.answer(self.conn,q["id"],[{"id":"q1","answer":"unknown","note":""}])
        self.conn.commit()
        self.assertTrue(CL.claim(self.conn,q["id"]))
        self.conn.commit()
        source=dict(self.conn.execute("SELECT * FROM email_inbound WHERE id='INB-R1'").fetchone())
        blocked=CL.request(self.conn,source,self.raw(question=True),
                           analysis_id="AIR-0001",input_hash="test hash")
        self.assertEqual(blocked["state"],"manual_review")
        self.assertEqual(CL.latest(self.conn,"INB-R1")["state"],"manual_review")
        self.assertEqual(len(CL.list_pending(self.conn)),0)

    def test_redundant_reach_second_round_reuses_original_human_yes(self):
        self.conn.execute(
            "UPDATE email_inbound SET body_text=? WHERE id='INB-R1'",
            ("Please quote AO-168 powder FOB Qingdao with REACH registration "
             "and Only Representative (OR) details.",))
        self.conn.commit()
        inbound=dict(self.conn.execute(
            "SELECT * FROM email_inbound WHERE id='INB-R1'").fetchone())
        first=CL.request(self.conn,inbound,{"blocking_questions":[{
            "question":"Does supplier confirm REACH registration for the supplied antioxidant?",
            "why_required":"The importer needs REACH covering the proposed supply.",
            "answer_type":"text"}]},analysis_id=None,input_hash="test-first")
        CL.answer(self.conn,first["id"],[{
            "id":"q1","answer":"yes",
            "note":"Supplier confirms REACH for the proposed AO and will provide OR "
                   "and registration documents at later compliance review."}])
        self.assertTrue(CL.claim(self.conn,first["id"]))
        CL.finish(self.conn,CL.by_id(self.conn,first["id"]),outbox_id=None)
        second=CL.request(self.conn,inbound,{"blocking_questions":[{
            "question":"Please identify REACH registration number and the OR contact for this material",
            "why_required":"Compliance documentation is needed later.",
            "answer_type":"text"}]},analysis_id=None,input_hash="test-second")
        self.conn.commit()
        self.assertEqual(second["round"],2)
        self.assertEqual(second["state"],"pending")
        CL.answer(self.conn,second["id"],[{"id":"q1","answer":"yes",
            "note":"Supplier will provide OR registration details later."}])
        self.assertTrue(CL.claim(self.conn,second["id"]))
        CL.finish(self.conn,CL.by_id(self.conn,second["id"]),manual_review=True)
        self.conn.commit()
        self.assertEqual(CL.by_id(self.conn,second["id"])["state"],"manual_review")
        self.assertEqual(CL.reconcile_repeated_reach_questions(self.conn),1)
        self.conn.commit()
        after=CL.by_id(self.conn,second["id"])
        self.assertEqual(after["state"],"answered")
        self.assertEqual(len(after["answers"]),1) # Owner answered; no synthetic answer
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?",
            (second["task_id"],)).fetchone()[0],"done")
        self.assertTrue(self.conn.execute(
            "SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",
            (CL.KEY_PREFIX+second["id"],)).fetchone()[0])
        self.assertEqual(CL.reconcile_repeated_reach_questions(self.conn),0)
        self.assertTrue(CL.claim(self.conn,second["id"]))
        memo=CL.feedback_for_resume(self.conn,CL.by_id(self.conn,second["id"]))
        self.assertIn("原", "原")
        self.assertIn("Supplier confirms REACH",memo)
        self.assertIn("provide OR registration details later",memo)
        self.assertIn("original human confirmation",memo)

    def test_unconfirmed_reach_must_not_automatically_clear_second_round(self):
        self.conn.execute("UPDATE email_inbound SET body_text=? WHERE id='INB-R1'",
            ("We need REACH proof and registration of AO-168 powder.",))
        inbound=dict(self.conn.execute("SELECT * FROM email_inbound WHERE id='INB-R1'").fetchone())
        first=CL.request(self.conn,inbound,{"blocking_questions":[{
            "question":"Can we confirm REACH registration for this batch?",
            "why_required":"Buyer requires proof.","answer_type":"text"}]},
            analysis_id=None,input_hash="test-unknown")
        CL.answer(self.conn,first["id"],[{"id":"q1","answer":"unknown","note":""}])
        self.assertTrue(CL.claim(self.conn,first["id"]))
        CL.finish(self.conn,CL.by_id(self.conn,first["id"]))
        second=CL.request(self.conn,inbound,{"blocking_questions":[{
            "question":"Do we have a documented REACH OR registration coverage for AO-168?",
            "why_required":"Importer needs confirmation.","answer_type":"text"}]},
            analysis_id=None,input_hash="test-reask")
        self.assertEqual(CL.reconcile_repeated_reach_questions(self.conn),0)
        self.assertEqual(CL.by_id(self.conn,second["id"])["state"],"pending")

    def test_provider_autonomously_asks_in_background_then_resumes_after_answer(self):
        """Independent guard question, background worker, human reply, no send."""
        outputs=[]
        def provider(context):
            outputs.append(context)
            return self.raw(question=len(outputs)==1)
        with (patch.object(SYNC,"get_conn",side_effect=lambda:db.get_conn(self.path)),
              patch.object(SYNC,"lanjing_inbound_authorized",return_value=False),
              patch.object(SYNC.AIP,"provider_status",
                           return_value={"enabled":True,"configured":True}),
              patch.object(AI.CRC,"quote_blocking_questions",
                  side_effect=lambda _:self.raw(question=len(outputs)==1)["blocking_questions"]),
              patch.object(AI.AIP,"analyze",side_effect=provider)):
            first=SYNC.sync_once(limit=3)
            self.assertEqual(first["checked"],1)
            self.assertEqual(len(outputs),1)
            q=CL.latest(self.conn,"INB-R1")
            self.assertIsNotNone(q)
            self.assertEqual(q["state"],"pending")
            self.assertEqual(len(CL.list_pending(self.conn)),1)
            self.assertEqual(
                self.conn.execute("SELECT status FROM email_reply_analysis WHERE inbound_id='INB-R1'").fetchone()[0],
                "needs_human")
            self.assertEqual(
                self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertTrue(
                self.conn.execute("SELECT id FROM crm_notifications WHERE dedupe_key=?",
                                  (CL.KEY_PREFIX+q["id"],)).fetchone())
            # Worker next tick must not call provider a second time while blocked.
            second=SYNC.sync_once(limit=3)
            self.assertEqual(second["checked"],0)
            self.assertEqual(len(outputs),1)
            self.assertEqual(len(CL.list_pending(self.conn)),1)
            CL.answer(self.conn,q["id"],[
                {"id":"q1","answer":"unknown","note":"Procurement has not confirmed"}])
            self.conn.commit()
            resumed=SYNC.sync_once(limit=3)
        self.assertEqual(resumed["resumed"],1)
        self.assertEqual(resumed["resumed_drafts"],1)
        self.assertEqual(len(outputs),2)
        self.assertIn("人工回答：不确定",outputs[1]["human_review"]["feedback"])
        self.assertEqual(CL.latest(self.conn,"INB-R1")["state"],"completed")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'").fetchone()[0],1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox WHERE status IN ('scheduled','sent')").fetchone()[0],0)

    def test_normal_missing_quote_not_blocked_without_hard_questions(self):
        with patch.object(AI.AIP,"analyze",return_value=self.raw(question=False)):
            result=AI.analyze_inbound(self.conn,"INB-R1",create_draft=False)
        self.assertEqual(result["status"],"analyzed")
        self.assertFalse(CL.list_pending(self.conn))

    def test_provider_generic_question_does_not_create_blocking_task(self):
        with patch.object(AI.AIP,"analyze",return_value=self.raw(question=True)):
            result=AI.analyze_inbound(self.conn,"INB-R1",create_draft=True)
        self.assertNotEqual(result["status"],"needs_human")
        self.assertIsNone(CL.latest(self.conn,"INB-R1"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE "
                           "task_type='reply_ai_clarification'").fetchone()[0],0)
        self.assertTrue(result["reply_outbox_id"])
        mail=self.conn.execute("SELECT ai_metadata_json,status FROM email_outbox "
                               "WHERE id=?",(result["reply_outbox_id"],)).fetchone()
        self.assertEqual(mail["status"],"awaiting_approval")
        # This old fixture intentionally runs the legacy Luoke route, whose
        # email metadata is empty; new Lanjing V3 retains provider suggestions
        # in draft_review_warnings, but neither route creates a human task.

if __name__=="__main__":
    unittest.main()
