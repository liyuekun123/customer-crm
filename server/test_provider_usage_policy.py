import json
import sqlite3
import tempfile
import unittest
from unittest import mock

import db as CRM_DB
import email_ai_provider as AIP
import provider_usage_policy as PUP


class ProviderUsagePolicyTests(unittest.TestCase):
    def test_registered_provider_tasks_are_allowlisted(self):
        expected = {
            "research_prospect_business_v2",
            "discover_procurement_contacts_v1",
            "classify_inbound_inquiry_v1",
            "extract_bounce_replacement_contacts_v1",
            "classify_prospect_relevance_v1",
            "analyze_customer_reply_v1",
            "generate_whatsapp_reply_assist_v1",
            "generate_bounce_recovery_whatsapp_v1",
            "generate_opportunity_whatsapp_v1",
            "generate_customer_followup_v1",
            "generate_initial_outreach_v1",
            "generate_linkedin_outreach_v1",
        }
        status = PUP.status()
        self.assertEqual(set(status["allowed_tasks"]), expected)
        for task in expected:
            out = PUP.require_task(task)
            self.assertEqual(out["task"], task)
            self.assertEqual(out["policy_version"], PUP.VERSION)

    def test_deterministic_crm_tasks_are_not_provider_tasks(self):
        for task in PUP.DETERMINISTIC_ONLY:
            with self.subTest(task=task):
                with self.assertRaises(PUP.ProviderUsagePolicyError):
                    PUP.require_task(task)

    def test_unknown_or_empty_provider_task_fails_closed(self):
        for task in ("", "mx_check_v2", "close_customer_cycle_v1", "send_email_now"):
            with self.subTest(task=task):
                with self.assertRaises(PUP.ProviderUsagePolicyError):
                    PUP.require_task(task)

    def test_codex_schema_cannot_bypass_provider_policy(self):
        with self.assertRaises(PUP.ProviderUsagePolicyError):
            AIP._codex_schema("mx_check")

    def test_autonomous_business_research_schema_is_evidence_only(self):
        schema = AIP._codex_schema("research_prospect_business_v2")
        self.assertIn("evidence", schema["properties"])
        self.assertIn("commercial_hypothesis", schema["properties"])
        self.assertIn("outbound_authorized", schema["properties"])
        self.assertNotIn("suggested_body", schema["properties"])
        self.assertNotIn("send", schema["properties"])

    def test_research_model_cannot_grant_outreach_or_sku_purchase_proof(self):
        with mock.patch.object(AIP, 'MODE', 'codex'), mock.patch.object(
                AIP, '_codex_request', return_value={
                    'outbound_authorized': True,
                    'sku_purchase_verified': True,
                    'evidence': [],
                }):
            result = AIP.research_prospect_business({'company_name': 'Synthetic Buyer'})
        self.assertFalse(result['outbound_authorized'])
        self.assertFalse(result['sku_purchase_verified'])
        self.assertEqual(result['evidence_status'], 'unverified_model_leads')

    def test_provider_status_exposes_usage_policy(self):
        status = AIP.provider_status()
        policy = status["provider_usage_policy"]
        self.assertEqual(policy["version"], PUP.VERSION)
        self.assertIn("mx_check", policy["deterministic_only"])
        self.assertEqual(status["skill_routing_version"], AIP.SKILL_ROUTING_VERSION)
        self.assertEqual(set(status["routable_skills"]), set(AIP._SKILL_DISPLAY))

    def test_skill_routing_is_task_aware_not_all_skills_every_time(self):
        base = {
            "luoke_business_context": {"customer_copy_policy": {"mandatory": True}},
            "customer": {"id": "CUS-TEST"},
            "contact": {"id": "CON-TEST", "role": "Purchasing Manager", "role_class": "buyer"},
        }
        ordinary = AIP.skill_route(
            "generate_customer_followup_v1",
            {**base, "allowed_products": [{"code": "AO-1010"}]},
        )
        self.assertEqual(
            ordinary["skills"],
            ["luoke_crm_maintain", "foreign_trade_expert"],
        )
        product_context_only = AIP.skill_route(
            "generate_customer_followup_v1",
            {**base, "focus_products": ["AO-1010"], "task": {"action": "Follow up on our quotation"}},
        )
        self.assertEqual(
            product_context_only["skills"],
            ["luoke_crm_maintain", "foreign_trade_expert"],
        )

        technical = AIP.skill_route(
            "generate_customer_followup_v1",
            {**base, "task": {"action": "Discuss formulation dosage and resin compatibility"}},
        )
        self.assertIn("chemical_technical_expert", technical["skills"])
        self.assertNotIn("contact_research", technical["skills"])

        recommendation = AIP.skill_route(
            "analyze_customer_reply_v1",
            {**base, "inbound": {"body_text": "Can you recommend a suitable antioxidant for this application?"}},
        )
        self.assertIn("chemical_technical_expert", recommendation["skills"])

        contact_lookup = AIP.skill_route(
            "analyze_customer_reply_v1",
            {**base, "inbound": {"body_text": "Please contact our purchasing contact for this project."}},
        )
        self.assertIn("contact_research", contact_lookup["skills"])

        linkedin = AIP.skill_route(
            "generate_linkedin_outreach_v1",
            {**base, "research_sources": [{"url": "https://example.com"}]},
        )
        self.assertEqual(
            linkedin["skills"][:3],
            ["luoke_crm_maintain", "foreign_trade_expert", "contact_research"],
        )

        docs = AIP.skill_route(
            "analyze_customer_reply_v1",
            {**base, "inbound": {"body_text": "Please send TDS and SDS for the product."}},
        )
        self.assertIn("tds_sds_branding", docs["skills"])
        self.assertIn("chemical_technical_expert", docs["skills"])

        triage = AIP.skill_route(
            "classify_prospect_relevance_v1",
            {"official_evidence": [{"source_url": "https://example.com"}]},
        )
        self.assertEqual(triage["skills"], ["luoke_crm_maintain", "contact_research"])
        self.assertFalse(triage["jev_routing"]["forced"])

        ordinary_reply = AIP.skill_route(
            "analyze_customer_reply_v1",
            {**base, "inbound": {"body_text": "Thank you, we will review and revert."}},
        )
        self.assertEqual(
            ordinary_reply["skills"],
            ["luoke_crm_maintain", "foreign_trade_expert"],
        )

    def test_routed_skills_are_actually_read_and_hashed(self):
        route = AIP.skill_route(
            "generate_customer_followup_v1",
            {
                "luoke_business_context": {"customer_copy_policy": {"mandatory": True}},
                "customer": {"id": "CUS-TEST"},
                "contact": {"role": "Purchasing Manager", "role_class": "buyer"},
            },
        )
        bundle, manifests = AIP._load_routed_skills(route)
        self.assertTrue(bundle)
        self.assertEqual([m["name"] for m in manifests], route["skills"])
        for manifest in manifests:
            self.assertGreater(manifest["bytes"], 0)
            self.assertEqual(len(manifest["sha256"]), 64)

    def test_provider_audit_persists_skill_route_and_loaded_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            old_path = CRM_DB.DB_PATH
            CRM_DB.DB_PATH = td + "/provider-audit.db"
            try:
                conn = sqlite3.connect(CRM_DB.DB_PATH)
                conn.execute(
                    """CREATE TABLE provider_call_audit (
                         id TEXT PRIMARY KEY, task_name TEXT NOT NULL, prompt_version TEXT NOT NULL,
                         provider_mode TEXT NOT NULL, model TEXT, status TEXT NOT NULL,
                         customer_id TEXT, crm_task_id TEXT, event_id TEXT, inbound_id TEXT,
                         skill_routing_version TEXT NOT NULL, skill_routing_json TEXT NOT NULL,
                         skills_loaded_json TEXT NOT NULL, skill_manifests_json TEXT NOT NULL,
                         jev_policy_json TEXT NOT NULL, error TEXT, started_at TEXT,
                         finished_at TEXT, created_at TEXT
                       )"""
                )
                conn.commit()
                conn.close()

                context = {
                    "customer": {"id": "CUS-TEST"},
                    "task": {"id": "TSK-TEST", "action": "Follow up"},
                    "contact": {"role": "Purchasing Manager", "role_class": "buyer"},
                }
                route = AIP.skill_route("generate_customer_followup_v1", context)
                _, manifests = AIP._load_routed_skills(route)
                meta = AIP._provider_audit_meta(
                    "generate_customer_followup_v1", "test-prompt-v1", context,
                    route, manifests, "2026-10-04 20:00:00",
                )
                result = AIP._finish_provider_audit({"summary": "ok"}, meta)
                audit = result["_provider_audit"]
                self.assertTrue(audit["audit_persisted"])
                self.assertEqual(audit["skills_loaded"], route["skill_display"])
                self.assertEqual(audit["skill_routing"], route["skill_display"])
                rows = AIP.recent_provider_call_audits(5)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["customer_id"], "CUS-TEST")
                self.assertEqual(rows[0]["crm_task_id"], "TSK-TEST")
                self.assertEqual(rows[0]["skills_loaded"], route["skills"])
                self.assertEqual(
                    json.loads(rows[0]["jev_policy_json"])["scope"],
                    "narrow semantic judgment only",
                )
            finally:
                CRM_DB.DB_PATH = old_path



if __name__ == "__main__":
    unittest.main()
