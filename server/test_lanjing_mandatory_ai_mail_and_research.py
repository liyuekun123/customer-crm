"""AI-only Lanjing mail creation and source-anchored research decision tests."""
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
import db
import agent_work_service as AWS
import lanjing_development_followup_service as F
import lanjing_existing_remediation_service as R

class LanjingMandatoryAI(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn=db.get_conn(str(Path(self.tmp.name)/"crm.db"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)

    def test_template_copy_cannot_create_outbox_in_lanjing(self):
        with patch.object(AWS.LBC,"PUBLIC_BRAND","lanjing"):
            draft=AWS._create_email_draft(
                self.conn,{"id":"CUS-FAKE"},{'id':'CT','email':'test@example.test'},
                'TSK-TEMP','PRO-TEMP','gateway',
                {"subject":"A prewritten template","body":"Dear Team, ...",
                 "provider":{"mode":"evidence_bounded_template"}})
        self.assertEqual(draft["blocked"],"ai_provider_required_no_template")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_retained_research_requires_real_official_evidence_for_ai(self):
        with patch("email_ai_provider.classify_prospect",
                   side_effect=AssertionError("no first-party evidence")):
            x=R._ai_semantic_evidence_review(
                {"name":"Synthetic Buyer"},{"status":"needs_review"})
        self.assertFalse(x["called"])

    def test_research_ai_quotes_must_match_the_first_party_page(self):
        task={"name":"Synthetic Buyer","domain":"synthetic.test",
              "task_type":R.PRODUCT,"action":"Compare polymer grade applications"}
        page={"source_url":"https://synthetic.test/about",
              "excerpt":"Synthetic Buyer makes polypropylene masterbatch and compound materials."}
        response={"decision":"relevant_buyer","confidence":0.95,
                  "evidence_refs":[
                      {"source_url":page["source_url"],
                       "excerpt":"makes polypropylene masterbatch and compound"},
                      {"source_url":"https://evil.test/",
                       "excerpt":"Synthetic Buyer imports AO-168 daily"}]}
        with patch("email_ai_provider.provider_status",
                   return_value={"callable":True,"mode":"codex"}),\
             patch("email_ai_provider.classify_prospect",return_value=response) as provider:
            out=R._ai_semantic_evidence_review(
                task,{"official_evidence":[page]})
        self.assertEqual(out["status"],"reviewed")
        self.assertTrue(out["advisory_only"])
        self.assertEqual(len(out["grounded_evidence_refs"]),1)
        self.assertIn("official_evidence",provider.call_args.args[0])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_followup_ai_uses_actual_sent_message_and_stops_if_provider_fails(self):
        customer={"id":"CUS-S","name":"Synthetic Polymer Trading","country":"Germany"}
        contact={"name":"Purchasing Team","role_class":"采购"}
        prior={"id":"EML-SENT","subject":"Additives introduction",
               "sent_at":"2026-10-20 10:00:00",
               "body_text":"Our first verified introductory email from Qingdao, China.",
               "to_addr":"buy@synthetic.test"}
        task={"id":"TSK-TOUCH","action":"Follow up on sent mail",
              "due_date":"2026-10-27 09:00:00"}
        history={"evidence":[{"source":"actual_email_sent",
                              "observed_at":"2026-10-20 10:00:00"}]}
        payload={"suggested_subject":"Re: Additives introduction",
                 "suggested_body":("Dear Team, I am following up on the introductory "
                     "message I sent last week from Qingdao Lanjing Chemical in China. "
                     "If your team is evaluating alternative sources for additives, "
                     "could you tell me which purchasing colleague should receive "
                     "a short catalogue for consideration? Thank you."),
                 "confidence":0.93,"risk_flags":[],"focus_products":[]}
        with patch.object(F.FIRST,"_products",return_value=([],[])),\
             patch.object(F.LBC,"provider_context",return_value={
                 "customer_copy_policy":{"mandatory":True}}),\
             patch("email_ai_provider.provider_status",
                   return_value={"callable":True,"mode":"codex"}),\
             patch("email_ai_provider.generate_followup",return_value=payload) as model:
            draft=F._generate_ai_followup(
                self.conn,customer,contact,prior,task,history)
            self.assertIsNotNone(draft)
            ctx=model.call_args.args[0]
            self.assertEqual(ctx["latest_outbound"]["sent_at"],prior["sent_at"])
            self.assertEqual(ctx["task"]["id"],task["id"])
            self.assertEqual(ctx["evidence"],history["evidence"])
        with patch.object(F.FIRST,"_products",return_value=([],[])),\
             patch.object(F.LBC,"provider_context",return_value={
                 "customer_copy_policy":{"mandatory":True}}),\
             patch("email_ai_provider.provider_status",
                   return_value={"callable":True,"mode":"codex"}),\
             patch("email_ai_provider.generate_followup",
                   side_effect=RuntimeError("provider unavailable")):
            self.assertIsNone(F._generate_ai_followup(
                self.conn,customer,contact,prior,task,history))

if __name__=="__main__":
    unittest.main()
