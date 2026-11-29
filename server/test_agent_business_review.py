import unittest
from unittest.mock import Mock
import agent_business_review as R
from agent_contracts import digest

SCHEMA=R.obj({"body":R.text(1000)})
DRAFT={"body":"The TDS is attached."}
FIXED={"body":"I'll check whether the TDS is available."}
FACTS={"tds_availability":"unknown","attachments":[]}
ISSUE={"category":"commitment","excerpt":"The TDS is attached.","reason":"No attachment exists.","correction":"Offer to check availability."}
PASS={"decision":"pass","issues":[],"summary":"Materially suitable."}
REVISE={"decision":"revise","issues":[ISSUE],"summary":"Unsupported attachment."}

class BusinessReviewTests(unittest.TestCase):
    def run_review(self,review,revise,checkpoint=None):
        return R.review_once("analyze_customer_reply_v1",FACTS,DRAFT,SCHEMA,
            review_call=review,revise_call=revise,checkpoint=checkpoint or Mock())
    def test_one_revision_and_independent_recheck(self):
        reviewer=Mock(side_effect=[REVISE,PASS]);writer=Mock(return_value=FIXED);save=Mock()
        out=self.run_review(reviewer,writer,save)
        self.assertEqual(out["state"],"review_pass");self.assertEqual(out["output"],FIXED)
        self.assertEqual(reviewer.call_count,2);writer.assert_called_once()
        self.assertEqual(save.call_count,3)
        self.assertEqual(out["reviews"][1]["draft_hash"],digest(FIXED))
        self.assertIn("No attachment exists.",writer.call_args.args[0])
    def test_pass_without_revision(self):
        writer=Mock();reviewer=Mock(return_value=PASS)
        self.assertFalse(self.run_review(reviewer,writer)["revised"])
        writer.assert_not_called();reviewer.assert_called_once()
    def test_second_failure_retains_revision_but_never_admits_it(self):
        reviewer=Mock(side_effect=[REVISE,{**REVISE,"issues":[{**ISSUE,"excerpt":""}]}])
        writer=Mock(return_value=FIXED);out=self.run_review(reviewer,writer)
        self.assertEqual(out["state"],"needs_human");self.assertIsNone(out["output"])
        self.assertEqual(out["revision"],FIXED);writer.assert_called_once()
    def test_ambiguous_or_unbound_review_fails_without_revision(self):
        for v in [{**PASS,"issues":[ISSUE]},{**REVISE,"issues":[{**ISSUE,"excerpt":"not in draft"}]}]:
            writer=Mock()
            with self.assertRaises(ValueError):self.run_review(Mock(return_value=v),writer)
            writer.assert_not_called()
    def test_unknown_review_never_retries(self):
        reviewer=Mock(side_effect=TimeoutError);writer=Mock()
        with self.assertRaises(TimeoutError):self.run_review(reviewer,writer)
        reviewer.assert_called_once();writer.assert_not_called()
    def test_human_needed_no_revision(self):
        writer=Mock()
        out=self.run_review(Mock(return_value={**REVISE,"decision":"needs_human"}),writer)
        self.assertIsNone(out["output"]);writer.assert_not_called()
