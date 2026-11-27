"""Synthetic Codex subprocess only: no billed AI calls or real customer DB."""
import json
import os
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import email_ai_provider as AIP
import provider_result_receipt as R


SCHEMA={"type":"object","additionalProperties":False,
        "properties":{"decision":{"type":"string","enum":["uncertain"]},
                      "confidence":{"type":"number","minimum":0,"maximum":1}},
        "required":["decision","confidence"]}
RESULT={"decision":"uncertain","confidence":0.5}


class PersistedResultReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)
        binary=patch.object(AIP,"CODEX_BIN","/bin/echo")
        binary.start()
        self.addCleanup(binary.stop)

    def test_exact_request_claim_no_concurrent_second_launch(self):
        key=R.digest_request(prompt="specific user/customer input",task="task",
            prompt_version="v1",model="gpt-mock",effort="medium",schema=SCHEMA)
        base=self.path/"results"
        receipt,old,origin=R.reserve(base,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual((old,origin),(None,"new"))
        self.assertEqual(receipt.stat().st_mode&0o777,0o700)
        with self.assertRaises(R.DuplicatePending):
            R.reserve(base,key,schema=SCHEMA,max_bytes=50000)
        R.commit(receipt,RESULT)
        _,replayed,label=R.reserve(base,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual(label,"cached")
        self.assertEqual(replayed,RESULT)
        self.assertEqual((receipt/"receipt.json").stat().st_mode&0o777,0o600)

    def test_context_model_skill_revision_changes_key(self):
        def k(prompt,model="test"):
            return R.digest_request(prompt=prompt,task="first_touch",
                prompt_version="v1",model=model,effort="medium",schema=SCHEMA)
        self.assertNotEqual(k("different buyer evidence A"),k("different buyer evidence B"))
        self.assertNotEqual(k("same buyer context","gpt-A"),k("same buyer context","gpt-B"))

    def test_pending_crash_without_result_never_rebills(self):
        key="a"*64
        receipt,_,_=R.reserve(self.path,key,schema=SCHEMA,max_bytes=50000)
        R.uncertain(receipt,"transport_ambiguous")
        with self.assertRaises(R.OutcomeUncertain):
            R.reserve(self.path,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual(R.summary(self.path)["by_status"]["uncertain"],1)

    def test_interrupted_worker_recovers_stable_valid_cli_result(self):
        key="b"*64
        receipt,_,_=R.reserve(self.path,key,schema=SCHEMA,max_bytes=50000)
        result=receipt/"cli_result.json"
        result.write_text(json.dumps(RESULT),encoding="utf-8")
        os.utime(result,(result.stat().st_atime,result.stat().st_mtime-600))
        _,data,kind=R.reserve(self.path,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual(data,RESULT)
        self.assertEqual(kind,"recovered")
        self.assertEqual(R.summary(self.path)["by_status"]["completed"],1)

    def test_invalid_or_tampered_result_rejected_without_rebilling(self):
        key="c"*64
        receipt,_,_=R.reserve(self.path,key,schema=SCHEMA,max_bytes=50000)
        R.commit(receipt,RESULT)
        (receipt/"receipt.json").write_text('{"decision":"invalid"}')
        with self.assertRaisesRegex(R.OutcomeUncertain,"corrupted"):
            R.reserve(self.path,key,schema=SCHEMA,max_bytes=50000)
        with self.assertRaises(ValueError):
            R._validate({"decision":"uncertain"},SCHEMA)

    def test_synthetic_cli_replay_does_not_call_subprocess_twice(self):
        settings=self.path/"settings.json"
        counts=[]
        def fake_run(args,**kwargs):
            target=Path(args[args.index("-o")+1])
            target.write_text(json.dumps({
              "decision":"uncertain","confidence":0.5,
              "business_role":"unknown","reason":"Synthetic fixture",
              "evidence_refs":[]}),encoding="utf-8")
            counts.append(1)
            return SimpleNamespace(returncode=0,stderr="")
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",settings),\
             patch.object(AIP,"CODEX_CWD",str(self.path)),\
             patch.object(AIP,"MODE","codex"),\
             patch.object(AIP,"resolve_codex_bin",return_value="/bin/echo"),\
             patch.object(AIP,"require_provider_enabled",return_value=None),\
             patch.object(AIP,"_persist_provider_call_audit",return_value=True),\
             patch.object(AIP.subprocess,"run",side_effect=fake_run):
            inputs={"prospect":{"company_name":"Entirely Synthetic"}}
            first=AIP._codex_request("classify_prospect_relevance_v1","fixture-v1",inputs)
            second=AIP._codex_request("classify_prospect_relevance_v1","fixture-v1",inputs)
        self.assertEqual(len(counts),1)
        self.assertEqual(first["decision"],second["decision"])
        self.assertEqual(second["_provider_audit"]["result_delivery_source"],"cached")
        self.assertEqual(R.summary(settings.parent/"provider_receipts")["by_status"]["completed"],1)

    def test_cli_nonzero_but_valid_output_is_recovered_not_recalled(self):
        settings=self.path/"settings2.json"
        def fake_run(args,**kwargs):
            target=Path(args[args.index("-o")+1])
            target.write_text(json.dumps({
              "decision":"uncertain","confidence":0.5,
              "business_role":"unknown","reason":"Synthetic",
              "evidence_refs":[]}),encoding="utf-8")
            return SimpleNamespace(returncode=1,stderr="network closed after writing output")
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",settings),\
             patch.object(AIP,"CODEX_CWD",str(self.path)),\
             patch.object(AIP,"MODE","codex"),\
             patch.object(AIP,"resolve_codex_bin",return_value="/bin/echo"),\
             patch.object(AIP,"require_provider_enabled",return_value=None),\
             patch.object(AIP,"_persist_provider_call_audit",return_value=True),\
             patch.object(AIP.subprocess,"run",side_effect=fake_run) as runner:
            data=AIP._codex_request("classify_prospect_relevance_v1","fixture-v1",
                                    {"prospect":{"company_name":"Synthetic"}})
            self.assertEqual(data["_provider_audit"]["result_delivery_source"],"cli_output_recovered")
            AIP._codex_request("classify_prospect_relevance_v1","fixture-v1",
                               {"prospect":{"company_name":"Synthetic"}})
            self.assertEqual(runner.call_count,1)

    def test_orphan_without_output_is_not_silently_rebilled(self):
        key="f"*64
        root=self.path/"result_store"
        old,_,_=R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        state=json.loads((old/"state.json").read_text())
        state["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                             dt.timedelta(hours=3)).isoformat()
        state.pop("owner_pid",None)  # legacy crash without PID metadata
        (old/"state.json").write_text(json.dumps(state))
        info=R.inspect(root,key[:20])
        self.assertTrue(info["can_confirm"])
        with self.assertRaises(R.OutcomeUncertain):
            R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual(R.inspect(root,key[:20])["status"],"uncertain")
        self.assertTrue(R.inspect(root,key[:20])["can_confirm"])
        self.assertEqual(R.summary(root)["by_status"]["uncertain"],1)
        self.assertFalse((old/"receipt.json").exists())

    def test_owner_confirmed_retry_archives_original_and_limits_to_once(self):
        key="e"*64
        root=self.path/"receipt_store"
        old,_,_=R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        state=json.loads((old/"state.json").read_text())
        state["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                             dt.timedelta(hours=2)).isoformat()
        state.pop("owner_pid",None)
        (old/"state.json").write_text(json.dumps(state))
        with self.assertRaises(R.OutcomeUncertain):
            R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        src,archive=R.archive_for_confirmed_retry(root,key[:20])
        self.assertEqual(src,old)
        self.assertFalse(src.exists())
        self.assertTrue((archive/"state.json").exists())
        self.assertTrue((archive/"recovery_decision.json").exists())
        fresh,data,source=R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual((fresh,data,source),(src,None,"new"))
        state=json.loads((fresh/"state.json").read_text())
        state["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                             dt.timedelta(hours=2)).isoformat()
        state.pop("owner_pid",None)
        (fresh/"state.json").write_text(json.dumps(state))
        with self.assertRaises(R.OutcomeUncertain):
            R.archive_for_confirmed_retry(root,key[:20])

    def test_existing_recoverable_result_never_exposes_paid_retry(self):
        key="d"*64
        root=self.path/"receipts"
        path,_,_=R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        state=json.loads((path/"state.json").read_text())
        state["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                             dt.timedelta(hours=2)).isoformat()
        state.pop("owner_pid",None)
        (path/"state.json").write_text(json.dumps(state))
        f=path/"cli_result.json"
        f.write_text(json.dumps(RESULT))
        os.utime(f,(f.stat().st_atime,f.stat().st_mtime-600))
        view=R.inspect(root,key[:20])
        self.assertFalse(view["can_confirm"])
        self.assertTrue(view["can_recover_output"])
        with self.assertRaises(R.OutcomeUncertain):
            R.archive_for_confirmed_retry(root,key[:20])
        _,data,source=R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        self.assertEqual((data,source),(RESULT,"recovered"))

    def test_fresh_live_owner_must_not_be_archived(self):
        key="9"*64
        root=self.path/"receipts"
        R.reserve(root,key,schema=SCHEMA,max_bytes=50000)
        self.assertFalse(R.inspect(root,key[:20])["can_confirm"])
        with self.assertRaises(R.OutcomeUncertain):
            R.archive_for_confirmed_retry(root,key[:20])


if __name__=="__main__":
    unittest.main()
