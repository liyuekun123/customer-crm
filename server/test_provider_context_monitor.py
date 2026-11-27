"""Context monitoring and duplicate-Provider-call regression, offline only."""
from contextlib import ExitStack
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import provider_context_monitor as MON
import provider_efficiency_guard as YIELD
import lanjing_development_activation_service as ACT
import lanjing_historical_referral_intelligence as HIST


class ContextMonitorTests(unittest.TestCase):
    def test_full_draft_context_is_counted_not_saved(self):
        context={
            "company_id":"LANJING",
            "prospect":{"company_name":"Synthetic Commercial Ltd."},
            "contact":{"role_class":"采购","name":"Synthetic Buyer"},
            "strategy":{"gateway_mode":False},
            "luoke_business_context":{"public_brand":"LANJING",
                "customer_copy_policy":{"mandatory":True}},
            "allowed_products":[{"code":"AO-1010"}],
            "full_historical_relationship":{
                "historical_company":"LUOKE",
                "archive_contact_ledger":[{"name":"Synthetic Buyer"}],
                "chronological_events_most_recent_first":[
                    {"summary":"Buyer explicitly referred purchasing team"}]},
        }
        manifest=[{"name":"luoke_crm_maintain",
                   "bytes":10000,"source_backed_sections":True,
                   "source_sha256":"sourcehash",
                   "selected_sections":["4. 联系人与渠道判断"]}]
        report=MON.measure("generate_initial_outreach_v1",context,manifest,
                           actual_input_bytes=19000)
        self.assertFalse(report["warnings"])
        self.assertEqual(report["historical_event_count"],1)
        self.assertEqual(report["historical_contact_count"],1)
        self.assertEqual(report["skill_excerpt_bytes"],10000)
        self.assertEqual(report["total_input_bytes"],19000)
        serialized=json.dumps(report,ensure_ascii=False)
        self.assertNotIn("Synthetic Buyer",serialized)
        self.assertNotIn("Synthetic Commercial",serialized)
        self.assertNotIn("Buyer explicitly referred",serialized)

    def test_missing_contact_or_policy_warns_without_leaking_content(self):
        report=MON.measure("generate_initial_outreach_v1",
            {"prospect":{"company_name":"Confidential"},"strategy":{}},
            [],actual_input_bytes=200000)
        self.assertIn("first_touch_contact_context_missing",report["warnings"])
        self.assertIn("mandatory_customer_copy_policy_missing",report["warnings"])
        self.assertIn("request_context_over_review_threshold",report["warnings"])
        self.assertFalse(report["safe_to_claim_full_requirements_coverage"])

    def test_aggregate_is_readonly_when_monitor_table_absent(self):
        conn=sqlite3.connect(":memory:");conn.row_factory=sqlite3.Row
        try:
            self.assertEqual(MON.aggregate(conn,since="2026-10-27")["monitored_calls"],0)
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='provider_prompt_context_audit'").fetchone())
        finally:conn.close()

    def test_aggregate_counts_source_warning_and_input_sizes(self):
        conn=sqlite3.connect(":memory:");conn.row_factory=sqlite3.Row
        try:
            conn.executescript("""
                CREATE TABLE provider_call_audit(
                  id TEXT,task_name TEXT,started_at TEXT,status TEXT);
                CREATE TABLE provider_prompt_context_audit(
                  audit_id TEXT,input_bytes INTEGER,skill_bytes INTEGER,
                  context_bytes INTEGER,context_metrics_json TEXT);
                INSERT INTO provider_call_audit VALUES(
                  'A-1','generate_initial_outreach_v1','2026-10-27 20:42:00','completed');
            """)
            r={"warnings":["first_touch_contact_context_missing"],
               "largest_context_components":{"full_historical_relationship":9000}}
            conn.execute("INSERT INTO provider_prompt_context_audit VALUES(?,?,?,?,?)",
                         ("A-1",26000,12000,11000,json.dumps(r)))
            got=MON.aggregate(conn,since="2026-10-27")
            self.assertEqual(got["monitored_calls"],1)
            self.assertEqual(got["warning_counts"]["first_touch_contact_context_missing"],1)
            self.assertEqual(got["task_summaries"][0]["average_input_bytes"],26000)
        finally:conn.close()

    def test_historical_evidence_is_not_sent_twice(self):
        history={"evidence":[
            {"evidence_id":"EV-1","evidence_kind":"customer_reply"},
            {"evidence_id":"EV-2","evidence_kind":"official_technical_evidence"},
            {"evidence_id":"EV-3","evidence_kind":"company_profile"}]}
        packed={
            "chronological_events_most_recent_first":[{"evidence_ref":"EV-1"}],
            "explicit_customer_referral":{"targets":[]},
            "archived_company_background":"existing company profile"}
        extra=HIST.provider_incremental_evidence(history,packed)
        self.assertEqual([x["evidence_id"] for x in extra],["EV-2"])


class DevelopmentActivationRejectionGuardTests(unittest.TestCase):
    def test_rejected_same_buyer_evidence_only_calls_provider_once(self):
        with tempfile.TemporaryDirectory() as td:
            conn=db.get_conn(str(Path(td)/"only_synthetic.db"))
            try:
                db.init_db(conn)
                conn.execute("""INSERT INTO customers(
                  id,name,domain,status,created_at,updated_at)
                  VALUES('CUS-SYN','Synthetic Supplier','synthetic.test','待开发',
                         '2026-10-27','2026-10-27')""")
                conn.execute("""INSERT INTO contacts(
                  id,customer_id,name,email,role,role_class,source,
                  verify_result,email_mx,verified_at,is_do_not_send)
                  VALUES('CON-SYN','CUS-SYN','Mock Buyer','buyer@synthetic.test',
                         'Purchasing','采购','fixture',
                         '通过',1,'2026-10-27',0)""")
                conn.commit()
                customer=dict(conn.execute(
                    "SELECT * FROM customers WHERE id='CUS-SYN'").fetchone())
                history={"contacts":[],"evidence":[],
                         "restrictions":[],"company":{"legacy_customer_id":"CUS-OLD"}}
                account={"customer":customer,"legacy_id":"CUS-OLD",
                         "address":"buyer@synthetic.test",
                         "product_codes":["AO-1010"],"evidence_refs":[],
                         "legacy_contact_id":None}
                def reject(*a,**k):
                    k["rejection_info"]["reasons"]=["copy_policy:insufficient_original_evidence"]
                    return None,None,"provider_copy_rejected"
                with ExitStack() as stack:
                    stack.enter_context(patch.object(ACT.FIRST,"_facts",
                        return_value=(customer,history)))
                    stack.enter_context(patch.object(ACT.REFERRAL,
                        "relationship_first_touch_block",return_value=None))
                    stack.enter_context(patch.object(ACT.FIRST,
                        "_restriction_errors",return_value=[]))
                    stack.enter_context(patch.object(ACT.POOL,
                        "_historical_research_allowed",return_value=True))
                    stack.enter_context(patch.object(ACT.FIRST,"_has_touch",return_value=False))
                    stack.enter_context(patch.object(ACT.FIRST,"_has_customer_inbound",return_value=False))
                    stack.enter_context(patch.object(ACT.FIRST,"_active_draft",return_value=False))
                    stack.enter_context(patch.object(ACT.FIRST,"_contact_errors",return_value=[]))
                    stack.enter_context(patch.object(ACT.FIRST,"_products",
                        return_value=([],[{"code":"AO-1010"}])))
                    stack.enter_context(patch.object(ACT.CONTINUITY,"classify",
                        return_value={"stage":"none","quoted_codes":[],
                                      "sampled_codes":[],"has_personal_relationship":False}))
                    stack.enter_context(patch.object(ACT.REFERRAL,"provider_history_pack",
                        return_value={"historical_company":"LUOKE",
                                      "archive_contact_ledger":[],
                                      "chronological_events_most_recent_first":[]}))
                    import lanjing_verified_research_outreach_service as OFFICIAL
                    called=stack.enter_context(patch.object(OFFICIAL,
                        "_ai_first_touch_copy",side_effect=reject))
                    import provider_skill_retrieval as SKILLS
                    stack.enter_context(patch.object(SKILLS,"source_revision",return_value="rev1"))
                    import email_ai_provider as AIP
                    stack.enter_context(patch.object(AIP,"current_model",return_value="mock"))
                    one=ACT._make_approval_draft(conn,"TSK-SYN",account)
                    two=ACT._make_approval_draft(conn,"TSK-SYN",account)
                self.assertEqual(one["blocked"],"provider_copy_rejected")
                self.assertEqual(two["blocked"],"identical_provider_copy_rejected")
                self.assertEqual(called.call_count,1)
                self.assertEqual(conn.execute("SELECT rejected_count FROM provider_copy_yield "
                    "WHERE customer_id='CUS-SYN' AND task_name=?",
                    ("generate_initial_outreach_v1:development_activation",)).fetchone()[0],1)
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM email_outbox").fetchone()[0],0)
            finally:conn.close()


if __name__=="__main__":
    unittest.main()
