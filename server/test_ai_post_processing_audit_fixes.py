"""Regression tests for AI post-processing audit fixes (R-01..R-31) and hard safety guardrails (S-01..S-09)."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_provider_adapter as ADAPTER
import ai_draft_integrity_service as INTEGRITY
import ai_material_claim_registry as MATERIAL
import antigravity_agent_transport as AGT
import antigravity_business_runtime as RUNTIME
import antigravity_public_tool as PTOOL
import antigravity_research_transport as RTRANS
import email_ai_service as EAIS
import email_bounce_contact_recovery as BOUNCE_REC
import email_followup_service as FOLLOWUP
import first_touch_focus_policy as FOCUS
import followup_commercial_intent as CINTENT
import initial_outreach_ai as IOAI
import lanjing_development_followup_service as DEV_FU
import lanjing_procurement_contact_research_service as PROC
import lanjing_retained_ai_fit_service as RETAINED_FIT
import luoke_business_context as LBC
import procurement_schedule_policy as PSCHED
import prospect_procurement_first_v3 as PPF3
import prospect_research_evidence_v2 as PREV2
import provider_efficiency_guard as PEG
import provider_result_receipt as RECEIPTS
from ai_commercial_contracts import CommercialContextV1, DraftProposalV1


class AIPostProcessingFixesTests(unittest.TestCase):
    # R-01: terminal_json accepts prose-wrapped JSON & extra properties stripped
    def test_r01_terminal_json_accepts_prose_wrapper_and_strips_extra_props(self):
        raw = 'Here is the requested JSON:\n```json\n{"a": "ok", "extra": 123}\n```\nHope this helps!'
        parsed = AGT.terminal_json(raw)
        self.assertEqual(parsed, {"a": "ok", "extra": 123})
        schema = {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "additionalProperties": False,
        }
        cleaned = AGT._strip_extra_properties(parsed, schema)
        self.assertEqual(cleaned, {"a": "ok"})

    # R-01: _check_receipt strips unbound research.sources instead of throwing
    def test_r01_check_receipt_strips_unbound_sources_and_normalizes_zero_network_status(self):
        schema = RUNTIME._receipt_schema(
            {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "research": {
                        "type": "object",
                        "properties": {
                            "status": {"type": "string"},
                            "sources": {"type": "array", "items": {"type": "object"}},
                        },
                        "required": ["status", "sources"],
                    },
                },
                "required": ["subject", "research"],
                "additionalProperties": False,
            },
            "gemini-4-neon-high",
            research=True,
        )
        scope = {
            "allowed_hosts": ["acme.com", "www.acme.com"],
            "search_queries": ["acme.com"],
            "dynamic_queries": True,
            "allow_public_urls": True,
            "max_searches": 2,
            "max_reads": 2,
        }
        data = {
            "result": {
                "subject": "Polymer additives",
                "research": {
                    "status": "completed",
                    "sources": [
                        {"url": "https://acme.com/about", "excerpt": "paraphrased text not literally on page"},
                        {"url": "https://acme.com/about", "excerpt": "exact text on page"},
                    ],
                },
            },
            "model": "gemini-4-neon-high",
            "conversation_id": "conv-123",
            "usage": {k: 1 for k in AGT.USAGE},
            "duration_seconds": 1.2,
            "research_receipt": {
                "searches": 1,
                "reads": 1,
                "search_attempts": 1,
                "read_attempts": 1,
                "originals": [
                    {
                        "status": "opened_original",
                        "url": "https://acme.com/about",
                        "final_url": "https://www.acme.com/about",
                        "fetched_at": "2026-12-03T00:00:00Z",
                        "body_sha256": "a" * 64,
                        "excerpt": "Welcome to Acme. Here is the exact text on page for testing.",
                        "truncated": False,
                    }
                ],
            },
        }
        RUNTIME._check_receipt(data, schema, scope)
        self.assertEqual(len(data["result"]["research"]["sources"]), 1)
        self.assertEqual(data["result"]["research"]["sources"][0]["excerpt"], "exact text on page")

    # R-02: corrupted cli_result.json no longer deadlocks inspect(); reasoning tokens & dated model names accepted
    def test_r02_corrupted_cli_result_unblocks_confirm_and_adapter_allows_reasoning_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            key = "a" * 64
            d = root / key
            d.mkdir()
            (d / "state.json").write_text(json.dumps({
                "status": "uncertain",
                "key": key,
                "created_at": "2026-01-01T00:00:00+00:00",
                "owner_pid": 99999999,
            }))
            (d / "cli_result.json").write_text("{corrupted json")
            info = RECEIPTS.inspect(root, key[:20], min_age=60)
            self.assertTrue(info["can_confirm"])
            self.assertFalse(info["can_recover_output"])

        # Reasoning tokens: total > prompt + completion should pass
        usage = ADAPTER._usage({"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 220})
        self.assertEqual(usage["total_tokens"], 220)
        # Dated snapshot model name should match
        self.assertTrue(ADAPTER._model_matches("gpt-4o-2024-08-06", "gpt-4o"))
        self.assertFalse(ADAPTER._model_matches("claude-3", "gpt-4o"))

    # R-16: dynamic search allows industry/non-English terms & subdomains/public URLs
    def test_r16_dynamic_search_and_subdomain_urls_allowed(self):
        scope = {
            "allowed_hosts": ["acme.com", "www.acme.com"],
            "search_queries": ["acme.com", "Acme Plastics"],
            "dynamic_queries": True,
            "public_identity_names": ["Acme Plastics"],
            "allow_public_urls": True,
            "max_searches": 3,
            "max_reads": 3,
        }
        self.assertTrue(PTOOL.valid_search({"query": "Acme Plastics PVC cable UV stabilizer purchasing"}, scope))
        self.assertTrue(PTOOL.valid_search({"query": "acme.com Einkauf Leiter Deutschland"}, scope))
        self.assertFalse(PTOOL.valid_search({"query": "acme.com john@acme.com"}, scope))
        self.assertTrue(PTOOL.valid_url({"url": "https://products.acme.com/additives"}, scope))
        self.assertTrue(PTOOL.valid_url({"url": "https://association.org/members"}, scope))

    # R-03 & R-23: procurement excerpt no longer cuts off email after person's name
    def test_r03_r23_procurement_excerpt_preserves_verified_email(self):
        prefix = "X " * 450  # 900 chars before name!
        page_text = (
            prefix
            + "Acme Plastics Ltd. Contact Team: John Doe, VP Procurement, email: john.doe@acmeplastics.com "
            + "Y " * 200
        )
        customer = {"name": "Acme Plastics Ltd", "domain": "acmeplastics.com"}
        row = {
            "name": "John Doe",
            "job_title": "Vice President Procurement",  # abbreviated/paraphrased vs VP Procurement
            "email": "john.doe@acmeplastics.com",
        }
        person = PROC._independently_supported_ai_person(
            page_text, customer, "https://acmeplastics.com/team", row
        )
        self.assertIsNotNone(person)
        self.assertEqual(person["email"], "john.doe@acmeplastics.com")
        # Email MUST be present in excerpt so persist() never strips it to None!
        self.assertIn("john.doe@acmeplastics.com", person["excerpt"].lower())
        self.assertTrue(PROC._sourced_buyer_route(person))

    # R-15: interrupted procurement with completed receipt requeues immediately instead of result_review
    def test_r15_procurement_interrupted_completed_receipt_replays(self):
        row = {"customer_id": "CUS-1", "owner_user_id": "usr_alex", "updated_at": "2026-12-03 10:00:00"}
        calls = [{"customer_id": "CUS-1", "status": "completed", "receipt_id": "abc123", "receipt_source": "new_antigravity_execution"}]
        reason, due, receipt = PSCHED._interrupted_decision(
            row, calls, "2026-12-03 10:05:00", budget=lambda: {"eligible": True}
        )
        self.assertEqual(reason, "completed_receipt_replay")
        self.assertEqual(due, "2026-12-03 10:05:00")
        self.assertIsNone(receipt)

    # R-25: prospect procurement-first accepts completed AI research even without keyless Bing hits
    def test_r25_prospect_procurement_research_complete_counts_ai(self):
        row = {
            "status": "done_no_buyer",
            "queries_json": json.dumps([
                {"category": "purchase_roles", "status": "unavailable", "results": 0, "source_urls": []},
                {"category": "ai_live_public_source", "status": "completed", "results": 0},
            ]),
        }
        self.assertTrue(PPF3.research_complete(row))

    # R-27: prospect_research_evidence_v2 accepts subdomains, ellipsis quotes, and core company name
    def test_r27_prospect_evidence_subdomains_and_ellipsis(self):
        self.assertTrue(PREV2._safe_official_url("acme.com", "https://products.acme.com/masterbatch"))
        self.assertTrue(PREV2._quote_in_text("polyolefin masterbatch ... uv stabilizers", "we produce polyolefin masterbatch and uv stabilizers for film"))
        self.assertEqual(PREV2._company_core("Acme Polymer Pvt. Ltd."), "acme polymer")

    # R-28: retained AI fit retries ungrounded after 24h cooldown
    def test_r28_retained_fit_ungrounded_retries_after_24h(self):
        existing = {"evidence_hash": "h1", "provider_status": "ungrounded", "analyzed_at": "2026-12-01 10:00:00"}
        self.assertFalse(RETAINED_FIT._review_due(existing, "h1", "2026-12-01 18:00:00"))
        self.assertTrue(RETAINED_FIT._review_due(existing, "h1", "2026-12-02 11:00:00"))

    # R-05, R-06, R-08, R-09, R-17: Alex Li allowed for usr_alex; risk_flags & low confidence advisory; family names allowed
    def test_r05_r06_r08_r09_r17_initial_outreach_validation_and_safety(self):
        ctx = {
            "luoke_business_context": {
                "product_policy": {
                    "sellable_product_catalog": [{"code": "AO-1010", "aliases": ["1010"]}]
                }
            },
            "allowed_products": [{"code": "AO-1010"}],
            "evidence": [],
            "strategy": {},
        }
        alex_emp = {"user_id": "usr_alex", "mailbox_account_id": "mb_alex", "signature_hash": "sig1"}
        other_emp = {"user_id": "usr_iris", "mailbox_account_id": "mb_iris", "signature_hash": "sig2"}
        payload = {
            "suggested_subject": "Antioxidant Supply for Film Production",
            "suggested_body": "Hi Team, this is Alex Li from Qingdao Lanjing Chemical. We can supply AO-1010.",
            "focus_products": ["Antioxidants", "AO 1010"],
            "risk_flags": ["general inbox only", "exact grade unconfirmed"],
            "confidence": 0.45,
        }
        # Alex himself MUST pass (R-05, R-06, R-08, R-17)
        out = IOAI.validate_generated(payload, ctx, "h", {}, alex_emp, "email", True, known_codes=lambda: {"AO-1010", "AO-9999"})
        self.assertTrue(out["ok"], out)
        self.assertTrue(out["metadata"]["provider_risk_advisories"])
        # Another employee claiming to be Alex Li MUST still be blocked (S-06/identity safety)
        out_other = IOAI.validate_generated(payload, ctx, "h", {}, other_emp, "email", True, known_codes=lambda: {"AO-1010", "AO-9999"})
        self.assertFalse(out_other["ok"])
        # Hard safety S-01: Luoke brand mention still blocked under Lanjing brand
        luoke_payload = {**payload, "suggested_body": "Hi, we are Luoke Chem at luokechem.com offering AO-1010."}
        with patch.object(LBC, "PUBLIC_BRAND", "lanjing"):
            out_luoke = IOAI.validate_generated(luoke_payload, ctx, "h", {}, alex_emp, "email", True, known_codes=lambda: {"AO-1010"})
        self.assertFalse(out_luoke["ok"])
        # Hard safety S-04: Unlisted SKU still blocked
        bad_sku = {**payload, "suggested_body": "Hi, this is Alex Li offering AO-9999."}
        out_sku = IOAI.validate_generated(bad_sku, ctx, "h", {}, alex_emp, "email", True, known_codes=lambda: {"AO-1010", "AO-9999"})
        self.assertFalse(out_sku["ok"])

    # R-07: provider_copy_yield no longer permanently freezes on approval_policy or first copy rejection
    def test_r07_efficiency_guard_bounded_cooldown(self):
        row_ap = {"evidence_hash": "h1", "last_outcome": "approval_policy", "rejected_count": 1, "last_attempt_at": "2026-12-03 10:00:00", "next_retry_at": None}
        self.assertFalse(PEG.attempt_allowed_for_row(row_ap, "h1", now="2026-12-03 10:30:00"))
        self.assertTrue(PEG.attempt_allowed_for_row(row_ap, "h1", now="2026-12-03 11:05:00"))

        row_cp = {"evidence_hash": "h1", "last_outcome": "provider_copy_rejected", "rejected_count": 1, "last_attempt_at": "2026-12-02 10:00:00", "next_retry_at": None}
        self.assertTrue(PEG.attempt_allowed_for_row(row_cp, "h1", now="2026-12-03 11:00:00"))

    # R-08 & R-18: focus policy accepts family names; material claim registry exempts questions/negations
    def test_r08_r18_focus_policy_and_material_claim_registry(self):
        self.assertEqual(
            FOCUS.rejected_focus_entries(
                ["Optical brighteners", "Light stabilizers", "AO 1010"],
                authorized_codes={"AO-1010"},
                authorized_families=set(),
            ),
            [],
        )
        self.assertEqual(
            FOCUS.rejected_focus_entries(
                ["AO-9999"],
                authorized_codes={"AO-1010"},
                authorized_families=set(),
            ),
            ["AO-9999"],
        )
        ctx = CommercialContextV1(
            customer_id="CUS-1", contact_id="CON-1", owner_user_id="usr_alex",
            stage="first_touch", channel="email", as_of="2026-12-03 10:00:00",
            company={"name": "Acme"}, recipient={"email": "buyer@acme.com"},
            evidence=[], seller_catalogue=[{"code": "AO-1010"}],
            seller_offer_candidates=[], correspondence={}, stage_requirements={},
            delivery_constraints={}, policy_version="v1",
        )
        draft = DraftProposalV1(
            context_hash=ctx.context_hash, customer_id="CUS-1", stage="first_touch", channel="email",
            subject="Antioxidant Supply",
            body="We are not a factory-direct plant. If you need REACH compliant grades for your film line, let us know.",
            selected_products=["Antioxidants", "AO-1010"],
            writing_decision={},
        )
        review = INTEGRITY.review(ctx, draft)
        self.assertEqual(review.hard_errors, [], review.hard_errors)
        # Hard safety S-02 & S-03 still enforced:
        bad_draft = DraftProposalV1(
            context_hash=ctx.context_hash, customer_id="CUS-1", stage="first_touch", channel="email",
            subject="Offer",
            body="We manufacture in our factory and quote FOB USD 2500/MT in stock now.",
            selected_products=["AO-1010"],
            writing_decision={},
        )
        bad_review = INTEGRITY.review(ctx, bad_draft)
        self.assertIn("false_manufacturer_identity", bad_review.hard_errors)
        self.assertIn("unverified_commercial_price", bad_review.hard_errors)

    # R-10 & R-19: followup commercial intent advisory-only; risk_flags advisory; similarity threshold 0.90
    def test_r10_r19_followup_normalization_and_commercial_intent(self):
        res = CINTENT.assess_draft(
            [
                {"id": "E1", "sent_at": "2026-12-01 10:00:00", "to": "info@acme.com", "body": "Please forward to purchasing team", "intents": ["procurement_referral"]},
                {"id": "E2", "sent_at": "2026-12-02 10:00:00", "to": "info@acme.com", "body": "Could you connect me with procurement?", "intents": ["procurement_referral"]},
            ],
            {"task_type": "no_reply_followup"},
            {"events": []},
            "As a trading supplier we can provide TDS and low-dust granules; could you forward to purchasing?",
        )
        self.assertEqual(res["decision"], "send_candidate")
        self.assertEqual(res["risk_flags"], [])
        self.assertIn("unnecessary_trading_supplier_label", res["advisories"])

        norm = FOLLOWUP._normalize(
            {
                "suggested_subject": "Re: Polymer additives",
                "suggested_body": "Hi, following up with AO-168 details and TDS options.",
                "focus_products": ["Antioxidants", "AO-168"],
                "risk_flags": ["no reply yet"],
            },
            {
                "allowed_products": [{"code": "AO-1010"}],
                "luoke_business_context": {
                    "product_policy": {
                        "sellable_product_catalog": [{"code": "AO-1010"}, {"code": "AO-168"}]
                    }
                },
                "latest_outbound": {"subject": "Polymer additives", "body": "Hi, introducing AO-1010 for your films."},
                "task": {"task_type": "no_reply_followup"},
            },
        )
        self.assertEqual(norm["risk_flags"], [])
        self.assertEqual(norm["provider_risk_advisories"], ["no reply yet"])
        self.assertIn("AO-168", norm["focus_products"])

    # R-11: TBC / app / seed / Rd no longer trigger false-positive unknown product
    def test_r11_common_english_words_not_flagged_as_unknown_products(self):
        text = "Hi from 123 Main Rd, our app supports seed batch trials; pricing TBC next week."
        self.assertEqual(LBC.product_mentions(text), [])
        # Actual explicit chemical context still detected:
        self.assertIn("APP", LBC.product_mentions("We supply flame retardant APP for polyolefins."))
        self.assertIn("AO-9999", LBC.product_mentions("We can offer AO-9999."))


if __name__ == "__main__":
    unittest.main()
