"""V3-05 regression: synthetic fixtures only, no live research."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import db
import prospect_research_acceptance_v3 as A
import prospect_research_benchmark_v2 as B
import prospect_research_evidence_v2 as V
import prospect_research_strategy_v2 as S
import prospect_research_v2_worker as W
import prospect_research_ledger_v2 as L
from test_prospect_research_benchmark_v2 import sample_rows

class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c=db.get_conn(str(Path(self.tmp.name)/"test.db"))
        db.init_db(self.c);self.addCleanup(self.c.close)
    def test_frozen_packet_without_live_data_is_not_a_pass(self):
        self.c.commit()
        before=self.c.total_changes
        out=A.snapshot(self.c)
        self.assertEqual(out["counts"]["cohort"],15)
        self.assertEqual(out["counts"]["actual_result_available"],0)
        self.assertEqual(out["independent_reference_available"],0)
        self.assertFalse(out["quality_gate_passed"])
        self.assertEqual(self.c.total_changes,before)
        self.assertTrue(all("archived_result" not in r for r in out["blind_reference_packet"]))
        self.assertTrue(all(r["independent_reference"] is None and r["v2_result"] is None for r in out["review_template"]))
        with self.assertRaises(ValueError):A.review_package({"reviews":out["review_template"],"candidate_packet":out["candidate_packet"]})
    def package(self):
        rows=sample_rows();frozen=[]
        for row,(cid,cohort) in zip(rows,A.fixed_cohort().items()):
            row.update(case_id=cid,cohort=cohort)
            actual={"case_id":cid,"cohort":cohort,"candidate_result_available":True,
                    "provider_execution_count":1,"provider_execution_unknown_count":0}
            fp=A.digest(actual);row["snapshot_sha256"]=fp
            frozen.append({"case_id":cid,"cohort":cohort,"snapshot_sha256":fp,"archived_result":actual})
            row["independent_reference"].update(reviewer="synthetic fixture",reference_artifact="fixture-reference",
                frozen_at="2026-01-01T00:00:00",blind_before_candidate_exposure=True,
                source_urls=["https://buyer.example/about"])
            row["v2_result"].update(reviewer="synthetic auditor",reviewed_at="2026-01-02T00:00:00",audit_artifact="fixture-audit")
        return {"reviews":rows,"candidate_packet":frozen}
    def test_package_rejects_missing_review_tamper_and_wrong_fixed_cohort(self):
        p=self.package()
        self.assertTrue(A.review_package(p)["strict_passed"])
        p["candidate_packet"][0]["archived_result"]["provider_execution_count"]=5
        with self.assertRaises(ValueError):A.review_package(p)
        p=self.package();p["reviews"][0]["independent_reference"]=None
        with self.assertRaises(ValueError):A.review_package(p)
        p=self.package();p["reviews"][0]["case_id"]="CUS-WRONG"
        with self.assertRaises(ValueError):A.review_package(p)
    def test_no_expanded_rollout_without_valid_independent_report(self):
        f=Path(self.tmp.name)/"report.json"
        with patch.dict(os.environ,{A.ACCEPTANCE_FLAG:str(f),W.FLAG:"1",W.ROLLOUT_FLAG:"expanded",W.QUALITY_GATE_FLAG:"1",W.COHORT_FLAG:""}):
            self.assertFalse(W._enabled())
            f.write_text(json.dumps({"reviews":[]}),encoding="utf8")
            self.assertFalse(W._enabled())
            # Pure fixture validation, never use it to enable production.
            f.write_text(json.dumps(self.package()),encoding="utf8")
            self.assertTrue(W._enabled())
    def test_explicit_zero_and_finite_values_required(self):
        rows=sample_rows();del rows[0]["v2_result"]["fabricated_contacts"]
        with self.assertRaises(ValueError):B.strict_acceptance(rows)
        rows=sample_rows();rows[0]["v2_result"]["research_minutes"]=float("inf")
        with self.assertRaises(ValueError):B.strict_acceptance(rows)
        rows=sample_rows();rows[0]["v2_result"].update(provider_cost_usd=None,cost_unavailable_reason="not recorded")
        out=B.strict_acceptance(rows)
        self.assertIsNone(out["provider_cost_usd"])
        self.assertFalse(out["cost_data_complete"])
    def test_bad_rows_do_not_starve_valid_sources_and_failed_fetch_counts_once(self):
        quote="We manufacture polymer compounds for industrial customers."
        urls=["https://other.example/a"]*4+["https://buyer.example/fail"]*2+["https://buyer.example/ok"]*2+["https://buyer.example/over"]
        rows=[{"dimension":"business","source_url":u,"excerpt":quote} for u in urls]
        fetched=[]
        def fetch(url):
            fetched.append(url)
            if url.endswith("fail"):raise OSError("synthetic")
            return "<html><body>"+quote+"</body></html>"
        r=V.verify("buyer.example",rows,fetcher=fetch,dns_checker=lambda _:None,max_sources=2)
        self.assertEqual(fetched,["https://buyer.example/fail","https://buyer.example/ok"])
        self.assertEqual(r["source_attempts"],2)
        self.assertEqual(r["verified_count"],2)
    def test_conflict_cannot_be_ready_even_with_covered_dimensions(self):
        e=[{"dimension":d,"source_url":"https://buyer.example/about","excerpt":"A sufficiently long synthetic excerpt."} for d in ("identity","business","category")]
        out=S.plan(e,unresolved_conflicts=["identity contradiction"])
        self.assertNotEqual(out["decision"],"business_assessment_ready")
        self.assertEqual(out["difficulty"],"complex")
        self.assertTrue(S.plan(e,unresolved_conflicts=["identity contradiction"],source_attempts=14)["stop"])
    def test_repeat_verified_quote_does_not_reset_no_value_streak(self):
        self.c.execute("INSERT INTO customers(id,name,domain,source_primary) VALUES('CUS-SYN','Synthetic','buyer.example','Prospect Discovery')")
        self.c.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('PRO-SYN','Synthetic','CUS-SYN')")
        self.c.execute("INSERT INTO tasks(id,customer_id,status,task_type,processing_state) VALUES('TSK-SYN','CUS-SYN','open',?,'research_running')",(W.TASK_TYPE,))
        item={"customer_id":"CUS-SYN","task_id":"TSK-SYN","attempt_index":0}
        verification={"verified":[{"dimension":"business","source_url":"https://buyer.example/about",
                         "excerpt":"We manufacture polymer compounds for industry.","verification":L.VERIFICATION}]}
        first=W._persist(self.c,item,{},verification=verification)
        second=W._persist(self.c,{**item,"attempt_index":1},{},verification=verification)
        third=W._persist(self.c,{**item,"attempt_index":2},{},verification=verification)
        self.assertEqual(first["new_verified_evidence_count"],1)
        self.assertEqual(second["zero_value_streak"],1)
        self.assertEqual(third["state"],"needs_human")
        self.assertEqual(len(L.read_verified(self.c,"CUS-SYN")),1)
    def test_no_call_deferral_keeps_attempt_budget_and_uncertain_isolated(self):
        self.c.execute("INSERT INTO customers(id,name) VALUES('CUS-SYN','Synthetic')")
        self.c.execute("INSERT INTO tasks(id,customer_id,status,processing_state,attempt_index,note) VALUES('TSK-SYN','CUS-SYN','open','research_running',2,?)",(json.dumps({"zero_value_streak":1}),))
        item={"task_id":"TSK-SYN"}
        W._defer_known_no_call_or_uncertain(self.c,item,reason="provider_paused_no_call")
        r=self.c.execute("SELECT attempt_index,processing_state,note FROM tasks WHERE id='TSK-SYN'").fetchone()
        self.assertEqual((r["attempt_index"],r["processing_state"]),(2,"research_retry_due"))
        self.assertEqual(json.loads(r["note"])["zero_value_streak"],1)
        self.c.execute("UPDATE tasks SET processing_state='research_running' WHERE id='TSK-SYN'")
        W._defer_known_no_call_or_uncertain(self.c,item,reason="uncertain",uncertain=True)
        self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE id='TSK-SYN'").fetchone()[0],"needs_human")
    def test_existing_complete_ledger_handoff_uses_no_provider(self):
        self.c.execute("""INSERT INTO customers(id,name,domain,source_primary,owner_user_id)
                          VALUES('CUS-SYN','Synthetic','buyer.example','Prospect Discovery','usr_alex')""")
        self.c.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('PRO-SYN','Synthetic','CUS-SYN')")
        self.c.execute("""INSERT INTO tasks(id,customer_id,status,task_type,processing_state,action,note,attempt_index)
                          VALUES('TSK-SYN','CUS-SYN','open',?,'research_retry_due',?,?,1)""",
                       (W.TASK_TYPE,W.ACTION_PREFIX,json.dumps({'buyer_fit_hypothesis':'likely_fit'})))
        L.append_verified(self.c,'CUS-SYN',[{'dimension':d,'source_url':'https://buyer.example/'+d,
            'excerpt':'Original synthetic company statement covering '+d,'verification':L.VERIFICATION}
            for d in ('identity','business','category')])
        self.c.commit()
        with patch.dict(os.environ,{W.FLAG:'1',W.COHORT_FLAG:'CUS-SYN',W.ROLLOUT_FLAG:'canary'}),patch.object(W.SCOPE,'active_company',return_value='LANJING'),patch.object(W,'get_conn',side_effect=lambda:db.get_conn(str(Path(self.tmp.name)/"test.db"))):
            out=W.run_batch(owner_user_id='usr_alex',provider=lambda *_:self.fail('must not invoke provider'))
        self.assertEqual(out['items'][0]['processing_state'],'research_review')
        self.assertTrue(out['items'][0]['next_action']['created'])
        self.assertEqual(self.c.execute("SELECT attempt_index FROM tasks WHERE id='TSK-SYN'").fetchone()[0],1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_receipt_checksum_required(self):
        import hashlib
        root=Path(self.tmp.name)/"receipts";root.mkdir()
        prefix='a'*20;folder=root/(prefix+'b'*44);folder.mkdir()
        raw=json.dumps({"company_identity":"Synthetic Ltd","business_model":"test"}).encode()
        (folder/"receipt.json").write_bytes(raw)
        (folder/"state.json").write_text(json.dumps({"status":"completed","key":folder.name,
            "receipt_sha256":hashlib.sha256(raw).hexdigest()}))
        audit={"id":"PCA-SYN","receipt_id":prefix}
        self.assertEqual(A._archived_receipt(root,audit)["original_provider_output"]["company_identity"],"Synthetic Ltd")
        (folder/"receipt.json").write_bytes(b'{}')
        self.assertIsNone(A._archived_receipt(root,audit))
