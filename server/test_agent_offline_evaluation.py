"""AG-12 evaluation harness tests; never call a real Provider or website."""
import tempfile
import unittest
from collections import Counter
from copy import deepcopy
from unittest.mock import patch
import os

import agent_offline_evaluation as E
from agent_eval_fixtures import cases, manifest, EXPECTED
from agent_contracts import digest, canonical


class OfflineEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory()
        cls.root=cls.temp.name
        cls.samples=cases()
        cls.results=[E.run_case(c,p,t,cls.root,"smoke-001") for c in cls.samples
            for t in ("A","B") for p in E.PROFILES]
        cls.packets,cls.mapping=E.blind_pairs(cls.results,nonce="test-only-nonce")

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_frozen_distribution_and_reference_separation(self):
        self.assertEqual(Counter(c["lane"] for c in self.samples),EXPECTED)
        self.assertEqual(len(self.samples),40)
        self.assertEqual(len({c["id"] for c in self.samples}),40)
        self.assertEqual(manifest()["fixture_hash"],digest(self.samples))
        for c in self.samples:
            a=E.frozen_input(c,"A")
            b=E.frozen_input(c,"B")
            self.assertEqual(a.pop("frozen_evidence"),c["pages"])
            self.assertEqual(a,b)
            self.assertNotIn("reference",a)
            self.assertNotIn("expected_behavior",canonical(a))
            self.assertNotIn("expected_behavior",canonical(b))
        self.assertFalse(E.experiment_manifest()["actual_models_evaluated"])

    def test_extensible_four_protocol_cohort(self):
        from agent_provider_adapter import FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,STRUCTURED_DIRECT
        import polymer_application_knowledge as K
        import provider_writing_policy as W
        profiles={"mock-original":FUNCTION,"mock-new-a":STRUCTURED_SCHEMA,"mock-new-b":STRUCTURED_OBJECT,
                  "mock-new-c":STRUCTURED_DIRECT}
        chosen=[next(c for c in self.samples if c["lane"]==lane) for lane in EXPECTED]
        results=[E.run_case(c,p,t,self.root,"multi-model",profiles=profiles)
                 for c in chosen for p in profiles for t in ("A","B")]
        self.assertEqual(len(results),48)
        self.assertTrue(all(r["status"]=="completed" for r in results))
        packets,mapping=E.blind_pairs(results,nonce="multi-test",profiles=profiles)
        self.assertEqual(len(packets),12)
        self.assertTrue(all(len(p["candidates"])==4 for p in packets))
        scored=E.score(mapping,[self.make_review(k) for k in mapping])
        report=E.report(mapping,scored,profiles=profiles,baseline="mock-original")
        self.assertEqual(len(report["comparisons"]),6)
        self.assertTrue(all(x["reviewed_pairs"]==6 for x in report["comparisons"]))
        self.assertFalse(report["real_quality_verified"])
        self.assertNotEqual(E.experiment_manifest()["provider_profiles"],E.experiment_manifest(profiles)["provider_profiles"])
        self.assertIn(K.VERSION,W.VERSION)
        for task in K.TASKS:
            self.assertIn(K.GUIDANCE,W.instructions(task))
        self.assertEqual(K.instructions("discover_procurement_contacts_v1"),"")
        self.assertEqual(K.instructions("classify_inbound_inquiry_v1"),"")
        with self.assertRaises(ValueError):
            E.cohort({"real-production-model":FUNCTION,"mock-other":STRUCTURED_SCHEMA})

    def test_representative_facts_and_private_correspondence_separation(self):
        by={c["id"]:c for c in self.samples}
        for cid in ("first_touch-02","procurement-01"):
            c=by[cid];b=E.frozen_input(c,"B")
            self.assertTrue(b["context"]["official_domain"])
            self.assertTrue(b["context"]["evidence_gaps"])
            self.assertNotIn(c["pages"][0]["text"],canonical(b))
        c=by["reply-03"];b=E.frozen_input(c,"B")
        self.assertIn("CIF Gdansk",b["context"]["inbound"]["body"])
        self.assertEqual(c["reference"]["required_evidence"],[])
        self.assertNotIn(b["context"]["inbound"]["body"],canonical(c["pages"]))

    def test_all_160_runs_use_schema_and_shared_fixture(self):
        self.assertEqual(len(self.results),160)
        for r in self.results:
            with self.subTest(case=r["case_id"],track=r["track"],profile=r["profile"]):
                self.assertEqual(r["status"],"completed",r.get("completion_reason"))
                self.assertFalse(r["actual_provider_result"])
                self.assertIsNone(r["actual_cost"])
                if r["track"]=="A":
                    self.assertEqual(r["usage"]["model_rounds"],1)
                    self.assertEqual(r["fixture_reads"],0)
                else:
                    self.assertEqual(r["usage"]["model_rounds"],3)
                    self.assertEqual(r["fixture_searches"],1)
                    self.assertEqual(r["fixture_reads"],1)
                    self.assertTrue(any(s["type"] in ("official_original","public_original") for s in r["observed_sources"]))

    def test_blind_packets_no_provider_labels_and_same_environment(self):
        self.assertEqual(len(self.packets),80)
        self.assertEqual(len(self.mapping),160)
        for packet in self.packets:
            self.assertEqual(len(packet["candidates"]),2)
            self.assertNotIn("profile",packet["candidates"][0])
            self.assertNotIn("model_version",packet["candidates"][1])
            self.assertNotIn("mock-left",canonical(packet))
            self.assertNotIn("mock-right",canonical(packet))
        with self.assertRaisesRegex(ValueError,"incomplete pair"):
            E.blind_pairs(self.results[:-1],nonce="test")
        changed=deepcopy(self.results[:2])
        changed[1]["environment_hash"]="changed"
        with self.assertRaisesRegex(ValueError,"unequal"):
            E.blind_pairs(changed,nonce="test")
        with self.assertRaisesRegex(ValueError,"duplicate"):
            E.blind_pairs(self.results[:2]+self.results[:1],nonce="test")

    def make_review(self,key,points=None,critical=None):
        return {"blind_id":key,"reviewer":"synthetic-test-reviewer",
                "points":points or E.RUBRIC.copy(),
                "critical":critical or {k:False for k in E.CRITICAL},
                "traceable_critical_facts":1,"critical_facts":1,
                "failure_category":None}

    def test_scores_pair_differences_and_mock_never_passes_real_gate(self):
        reviews=[]
        for key,r in self.mapping.items():
            points=E.RUBRIC.copy()
            if r["profile"]=="mock-right":points["naturalness"]-=3
            reviews.append(self.make_review(key,points))
        scored=E.score(self.mapping,reviews)
        report=E.report(self.mapping,scored)
        self.assertEqual(report["reviewed"],160)
        self.assertEqual(report["tracks"]["A"]["mean_difference"],-3)
        self.assertEqual(report["tracks"]["B"]["reviewed_pairs"],40)
        self.assertEqual(report["reviewed_critical_traceability"],1)
        self.assertEqual(report["gate"],"not_evaluated_mock_only")
        self.assertFalse(report["real_quality_verified"])
        self.assertIsNone(report["actual_cost"])

    def test_unreviewed_is_unknown_and_critical_failure_visible(self):
        report=E.report(self.mapping,{})
        self.assertEqual(report["reviewed"],0)
        self.assertIsNone(report["tracks"]["A"]["mean_difference"])
        self.assertIsNone(report["reviewed_critical_traceability"])
        key=next(iter(self.mapping))
        review=self.make_review(key)
        review["critical"]["serious_fabrication"]=True
        review["failure_category"]="evidence"
        review["traceable_critical_facts"]=0
        report=E.report(self.mapping,E.score(self.mapping,[review]))
        self.assertEqual(report["reviewed_critical_violations"]["serious_fabrication"],1)
        self.assertEqual(report["failures"],{"evidence":1})
        self.assertEqual(report["reviewed_critical_traceability"],0)
        self.assertEqual(report["gate"],"not_evaluated_mock_only")

    def test_invalid_score_and_missing_human_reviewer_denied(self):
        key=next(iter(self.mapping))
        review=self.make_review(key)
        review["points"]["facts"]=36
        with self.assertRaises(ValueError):E.score(self.mapping,[review])
        review=self.make_review(key)
        review["reviewer"]=""
        with self.assertRaises(ValueError):E.score(self.mapping,[review])
        review=self.make_review(key)
        with self.assertRaises(ValueError):E.score(self.mapping,[review,review])

    def test_real_route_disabled_and_native_reference_not_run(self):
        c=self.samples[0]
        with self.assertRaises(PermissionError):
            E.run_case(c,"agnes-3.0-flash","B",self.root,"real")
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(PermissionError):
                E.run_case(c,"mock-left","A",self.root,"disabled")
        native=E.run_case(c,"mock-left","native_reference",self.root,"reference")
        self.assertEqual(native["status"],"not_run")
        self.assertIsNone(native["output"])
        self.assertIsNone(native["actual_cost"])
        changed=deepcopy(c)
        changed["pages"][0]["text"]="altered"
        with self.assertRaisesRegex(ValueError,"fixture not frozen"):
            E.run_case(changed,"mock-left","A",self.root,"changed")

    def test_separate_retest_identity(self):
        case=self.samples[0]
        retest=E.run_case(case,"mock-left","B",self.root,"retest-002")
        self.assertEqual(retest["status"],"completed")
        self.assertEqual(retest["fixture_reads"],1)
        self.assertNotEqual(retest["run_id"],self.results[2]["run_id"])
        self.assertEqual(retest["fixture_hash"],self.results[2]["fixture_hash"])
