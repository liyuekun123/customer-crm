"""A/B budget and isolation tests; synthetic data only, no real Provider."""
import os
import tempfile
import json
from dataclasses import replace
import unittest
from pathlib import Path
from unittest.mock import patch

from test_ai_writing_three_layer_s1 import S1Contracts
import ai_writing_ab_preview as AB


class ABPreviewTests(S1Contracts):
    def setUp(self):
        super().setUp()
        self.tmp=tempfile.TemporaryDirectory()
        self.calls=[]
    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def provider(self,payload):
        self.calls.append(payload)
        return {"suggested_subject":"MCA additives for compounds",
                "suggested_body":"We can supply MCA for polymer additives.",
                "focus_products":["MCA"]}

    def options(self):
        return patch.dict(os.environ,{
            "AI_WRITING_AB_PREVIEW_ENABLED":"1",
            "AI_WRITING_PIPELINE_MODES":'{"first_touch":"canary"}',
            "AI_WRITING_CANARY_OWNERS":"usr_alex",
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X",
            "AI_WRITING_AB_DAILY_CAP":"1"},clear=False)

    def preview(self,**kwargs):
        return AB.run(self.context(),owner_user_id="usr_alex",
                      baseline_subject="Prior subject",
                      baseline_body="Old unsent draft reference.",
                      source_email_id="EML-EXAMPLE",
                      storage_dir=self.tmp.name,provider=self.provider,**kwargs)

    def test_default_closed_no_call(self):
        with patch.dict(os.environ,{"AI_WRITING_AB_PREVIEW_ENABLED":"0"}):
            with self.assertRaises(AB.PreviewDenied):self.preview()
        self.assertEqual(self.calls,[])

    def test_missing_customer_canary_denied(self):
        with patch.dict(os.environ,{"AI_WRITING_AB_PREVIEW_ENABLED":"1",
                  "AI_WRITING_PIPELINE_MODES":'{"first_touch":"shadow"}'}):
            with self.assertRaises(AB.PreviewDenied):self.preview()
        self.assertEqual(self.calls,[])

    def test_single_call_private_review_not_outbox(self):
        before=self.c.total_changes
        with self.options():result=self.preview()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.c.total_changes,before)
        self.assertEqual(result["baseline"]["subject"],"Prior subject")
        self.assertTrue(result["review"]["ready_for_human_review"])
        self.assertFalse(result["persisted_to_outbox"])
        self.assertFalse(result["approved"])
        self.assertFalse(result["sent"])
        record=Path(self.tmp.name)/"preview-audit.jsonl"
        self.assertEqual(record.stat().st_mode & 0o777,0o600)
        self.assertEqual(len(record.read_text().splitlines()),2)
        self.assertEqual((Path(self.tmp.name)/(result["preview_id"]+".json"))
                         .stat().st_mode & 0o777,0o600)
        self.assertNotIn("Old unsent draft reference",record.read_text())

    def test_daily_budget_blocks_second_call(self):
        with self.options():
            self.preview()
            with self.assertRaisesRegex(AB.PreviewDenied,"budget"):
                self.preview()
        self.assertEqual(len(self.calls),1)

    def test_failed_provider_still_consumes_budget(self):
        def fail(_):
            self.calls.append("failed")
            raise RuntimeError("provider unreachable")
        with self.options():
            with self.assertRaises(RuntimeError):
                AB.run(self.context(),owner_user_id="usr_alex",
                    baseline_subject="A",baseline_body="B",
                    source_email_id="EML-EXAMPLE",provider=fail,
                    storage_dir=self.tmp.name)
            with self.assertRaises(AB.PreviewDenied):self.preview()
        self.assertEqual(self.calls,["failed"])

    def test_foreign_owner_denied(self):
        with self.options():
            with self.assertRaises(AB.PreviewDenied):
                AB.run(self.context(),owner_user_id="usr_iris",
                    baseline_subject="A",baseline_body="B",
                    source_email_id="EML-EXAMPLE",provider=self.provider,
                    storage_dir=self.tmp.name)
        self.assertFalse(self.calls)

    def test_global_budget_blocks_second_customer(self):
        with self.options(),patch.dict(os.environ,{
            "AI_WRITING_CANARY_CUSTOMERS":"CUS-X,CUS-Y",
            "AI_WRITING_AB_GLOBAL_DAILY_CAP":"1"}):
            self.preview()
            second=replace(self.context(),customer_id="CUS-Y",
                           context_hash="")
            with self.assertRaisesRegex(AB.PreviewDenied,"global"):
                AB.run(second,owner_user_id="usr_alex",
                    baseline_subject="Another baseline",baseline_body="Body",
                    source_email_id="EML-SECOND",provider=self.provider,
                    storage_dir=self.tmp.name)
        self.assertEqual(len(self.calls),1)

    def test_provider_terminal_usage_only_and_no_raw_text(self):
        import email_ai_provider as AIP
        digest="a"*64
        path=Path(self.tmp.name)/"provider_receipts"/digest
        path.mkdir(parents=True)
        (path/"tool_events.jsonl").write_text(
            json.dumps({"type":"item.completed","item":{
                "text":"Untrusted private customer data"}})+"\n"+
            json.dumps({"type":"turn.completed","usage":{
                "input_tokens":123456,"cached_input_tokens":50000,
                "output_tokens":2345,"reasoning_output_tokens":200}})+"\n")
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",
                          Path(self.tmp.name)/"provider_runtime.json"):
            usage=AB._receipt_token_usage(digest[:20])
        self.assertEqual(usage["input_tokens"],123456)
        self.assertEqual(usage["output_tokens"],2345)
        self.assertNotIn("Untrusted",str(usage))


if __name__=="__main__":unittest.main()
