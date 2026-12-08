"""End-to-end integration tests for Lanjing Chemical Gemini Decision 1 V2 (Paid Tier isolated)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))


def _make_test_db():
    import db

    tmp = tempfile.NamedTemporaryFile(prefix="lanjing-gdec-v2-", suffix=".db", delete=False)
    tmp.close()
    conn = db.get_conn(tmp.name)
    db.init_db(conn, _force_sqlite_reference=True)
    return conn, Path(tmp.name)


class TestLanjingGeminiDecisionV2(unittest.TestCase):
    def setUp(self) -> None:
        import gemini_decision_engine as GDEC
        GDEC.clear_caches_for_test()

    def test_key_isolation_and_0600_enforcement(self) -> None:
        import gemini_decision_engine as GDEC

        with tempfile.TemporaryDirectory(prefix="lanjing-gemini-test-") as tmp:
            kf = Path(tmp) / "gemini_api_key"
            kf.write_text("AIza_lanjing_paid_tier_dummy\n", encoding="utf-8")
            os.chmod(kf, 0o644)
            with mock.patch.dict(os.environ, {"CRM_LANJING_GEMINI_KEY_FILE": str(kf)}, clear=False), \
                 mock.patch.object(GDEC, "_running_test_process", return_value=False):
                self.assertEqual(GDEC._load_api_key(), "")
                os.chmod(kf, 0o600)
                self.assertEqual(GDEC._load_api_key(), "AIza_lanjing_paid_tier_dummy")
                self.assertNotIn("key_file", GDEC.public_stats())

    def test_t1_t2_provider_triage_decision_real_entrypoint_and_competitor_fallthrough(self) -> None:
        import agent_work_service as AWS
        import email_ai_provider as AIP
        import gemini_decision_engine as GDEC

        conn, db_path = _make_test_db()
        try:
            now = "2026-12-08 17:00:00"
            # Candidate 1: Hybrid compounder + additive distributor (tests combined probability & real schema)
            conn.execute(
                """INSERT INTO prospect_candidates
                   (id,company_name,normalized_name,country,website,domain,discovery_status,created_at,updated_at)
                   VALUES('PRO-9001','DAMON S.r.l.','damon srl','Italy','https://damonsrl.com','damonsrl.com','discovered',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,provenance,observed_at,created_at)
                   VALUES('PEV-9001','PRO-9001','website_page','https://damonsrl.com/products','Products',
                          'DAMON S.r.l. distributes polymer compounds, color masterbatches, antioxidants, UV absorbers and flame retardants across Italy.',
                          0.9,'official_crawler',?,?)""",
                (now, now),
            )
            # Candidate 2: Peer flame-retardant competitor (like Gulec -> MUST fall through to Full AI!)
            conn.execute(
                """INSERT INTO prospect_candidates
                   (id,company_name,normalized_name,country,website,domain,discovery_status,created_at,updated_at)
                   VALUES('PRO-9002','Gulec Chemicals','gulec chemicals','Germany','https://gulec.com','gulec.com','discovered',?,?)""",
                (now, now),
            )
            conn.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,provenance,observed_at,created_at)
                   VALUES('PEV-9002','PRO-9002','website_page','https://gulec.com/gerphos','GERPHOS',
                          'Gulec Chemicals supplies proprietary GERPHOS halogen-free flame retardant additives for polymer compounding.',
                          0.9,'official_crawler',?,?)""",
                (now, now),
            )
            conn.commit()

            captured_inputs: list[str] = []

            def fake_eval(input_text, questions, **kwargs):
                captured_inputs.append(input_text)
                if "DAMON S.r.l." in input_text:
                    # Hybrid compounder + distributor: split single choice 0.46/0.44, combined 0.90!
                    return {
                        "answers": {
                            "buyer_relevance": {
                                "type": "choice",
                                "choice": "relevant_chemical_distributor",
                                "confidence": 0.46,
                                "probabilities": {
                                    "relevant_chemical_distributor": 0.46,
                                    "relevant_manufacturer_compounder": 0.44,
                                    "supplier_or_competitor_factory": 0.02,
                                    "unrelated_nonbuyer": 0.03,
                                    "uncertain": 0.05,
                                },
                            },
                            "product_fit_score": {"type": "score", "score": 2.6},
                            "is_real_b2b_buyer": {"type": "noul", "noul": 0.88},
                            "is_seo_keyword_stuffed_name": {"type": "noul", "noul": 0.05},
                        },
                        "usage": {"total_input_tokens": 512},
                        "_latency_ms": 1420,
                    }
                # Peer competitor Gulec: competitor_prob = 0.22 >= 0.15 -> MUST fall through!
                return {
                    "answers": {
                        "buyer_relevance": {
                            "type": "choice",
                            "choice": "relevant_manufacturer_compounder",
                            "confidence": 0.71,
                            "probabilities": {
                                "relevant_manufacturer_compounder": 0.71,
                                "relevant_chemical_distributor": 0.05,
                                "supplier_or_competitor_factory": 0.22,
                                "unrelated_nonbuyer": 0.01,
                                "uncertain": 0.01,
                            },
                        },
                        "product_fit_score": {"type": "score", "score": 2.5},
                        "is_real_b2b_buyer": {"type": "noul", "noul": 0.91},
                        "is_seo_keyword_stuffed_name": {"type": "noul", "noul": 0.10},
                    },
                    "usage": {"total_input_tokens": 480},
                    "_latency_ms": 1300,
                }

            full_ai_mock = mock.MagicMock(return_value={
                "decision": "nonbuyer",
                "confidence": 0.91,
                "business_role": "flame retardant supplier",
                "reason": "Peer flame retardant manufacturer",
                "evidence_refs": [{
                    "source_url": "https://gulec.com/gerphos",
                    "excerpt": "Gulec Chemicals supplies proprietary GERPHOS halogen-free flame retardant additives",
                }],
            })

            with mock.patch.object(GDEC, "available", return_value=True), \
                 mock.patch.object(GDEC, "evaluate", side_effect=fake_eval), \
                 mock.patch.object(AIP, "provider_status", return_value={"configured": True, "mode": "test", "model": "full-llm"}), \
                 mock.patch.object(AIP, "classify_prospect", full_ai_mock):
                # 1) DAMON S.r.l. must resolve directly via Gemini Decision 1 without calling full AI
                r1 = AWS._provider_triage_decision(conn, "PRO-9001")
                self.assertEqual(r1["decision"], "relevant_buyer")
                self.assertTrue(r1["auto_relevant"])
                self.assertGreaterEqual(r1["confidence"], 0.82)
                self.assertTrue(r1["evidence_refs"])
                full_ai_mock.assert_not_called()
                # Verify real prospect name, domain, and text were passed to GDEC (no dead-key bug!)
                self.assertTrue(any("DAMON S.r.l." in s and "damonsrl.com" in s and "antioxidants" in s for s in captured_inputs))
                # Verify persisted metadata_json accurately attributes gemini-decision-1
                ev_row = conn.execute(
                    "SELECT metadata_json FROM prospect_evidence WHERE candidate_id='PRO-9001' AND evidence_type='provider_triage' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                meta = json.loads(ev_row["metadata_json"])
                self.assertEqual(meta["triage_engine"], "gemini_decision")
                self.assertEqual(meta["model"], "gemini-decision-1")
                self.assertEqual(meta["input_tokens"], 512)
                self.assertEqual(meta["latency_ms"], 1420)

                # 2) Gulec must fall through to Full AI Provider due to competitor_prob >= 0.15
                r2 = AWS._provider_triage_decision(conn, "PRO-9002")
                full_ai_mock.assert_called_once()
                self.assertEqual(r2["decision"], "nonbuyer")
        finally:
            conn.close()
            db_path.unlink(missing_ok=True)

    def test_t3_contact_guard_both_channels_role_upgrade_and_cache(self) -> None:
        import gemini_decision_engine as GDEC
        import lanjing_procurement_contact_research_service as PR

        cust = {"name": "Nemitz GmbH", "domain": "nemitzgmbh.de", "country": "Germany"}
        call_count = {"n": 0}

        def fake_eval(input_text, questions, **kwargs):
            call_count["n"] += 1
            first_line = input_text.splitlines()[0] if input_text else ""
            if "Years Experience" in first_line or "Southern Products" in first_line:
                return {
                    "answers": {
                        "role_bucket": {"type": "choice", "choice": "not_a_person_or_unrelated", "confidence": 0.84},
                        "is_privacy_or_legal_officer": {"type": "noul", "noul": 0.01},
                        "is_decision_maker_or_buyer": {"type": "noul", "noul": 0.05},
                    },
                    "usage": {"total_input_tokens": 120},
                    "_latency_ms": 1100,
                }
            if "Markus" in first_line:
                return {
                    "answers": {
                        "role_bucket": {"type": "choice", "choice": "owner_ceo_md", "confidence": 0.96},
                        "is_privacy_or_legal_officer": {"type": "noul", "noul": 0.01},
                        "is_decision_maker_or_buyer": {"type": "noul", "noul": 0.94},
                    },
                    "usage": {"total_input_tokens": 140},
                    "_latency_ms": 1150,
                }
            if "Lukas Novak" in first_line:
                return {
                    "answers": {
                        "role_bucket": {"type": "choice", "choice": "privacy_dpo_legal", "confidence": 0.95},
                        "is_privacy_or_legal_officer": {"type": "noul", "noul": 0.97},
                        "is_decision_maker_or_buyer": {"type": "noul", "noul": 0.02},
                    },
                    "usage": {"total_input_tokens": 130},
                    "_latency_ms": 1000,
                }
            return {
                "answers": {
                    "role_bucket": {"type": "choice", "choice": "procurement_buyer", "confidence": 0.98},
                    "is_privacy_or_legal_officer": {"type": "noul", "noul": 0.01},
                    "is_decision_maker_or_buyer": {"type": "noul", "noul": 0.92},
                },
                "usage": {"total_input_tokens": 135},
                "_latency_ms": 1050,
            }

        page_text = (
            "Nemitz GmbH About Us: Years Experience High, Quality Manager plastic additives. "
            "Popa Daniel, Purchasing Manager daniel.popa@nemitzgmbh.de "
            "Southern Products, Marketing Manager division."
        )
        with mock.patch.object(GDEC, "available", return_value=True), \
             mock.patch.object(GDEC, "evaluate", side_effect=fake_eval):
            # 1) first_party_or_known_source (_extract_name_role_pairs) filters garbage and keeps real buyer
            leads = PR._extract_name_role_pairs(
                page_text, cust, "https://nemitzgmbh.de/about-us",
                fetched=True, category="first_party_or_known_source",
            )
            names = [x["name"] for x in leads]
            self.assertIn("Popa Daniel", names)
            self.assertNotIn("Years Experience High", names)
            self.assertNotIn("Southern Products", names)

            # 2) ai_original_source upgrades German Geschäftsführung from '商务' -> '管理层'
            exec_lead = PR._independently_supported_ai_person(
                "Nemitz GmbH Impressum: Vertreten durch die Geschäftsführung Markus Schöppner.",
                cust,
                "https://nemitzgmbh.de/impressum/",
                {"name": "Markus Schöppner", "job_title": "Geschäftsführung"},
            )
            self.assertIsNotNone(exec_lead)
            self.assertEqual(exec_lead["decision_role_bucket"], "owner_ceo_md")
            self.assertEqual(exec_lead["role_class"], "管理层")

            # 3) Second lookup of same person hits LRU cache (no extra evaluate call)
            before = call_count["n"]
            exec_lead_2 = PR._independently_supported_ai_person(
                "Nemitz GmbH Impressum: Vertreten durch die Geschäftsführung Markus Schöppner.",
                cust,
                "https://nemitzgmbh.de/impressum/",
                {"name": "Markus Schöppner", "job_title": "Geschäftsführung"},
            )
            self.assertIsNotNone(exec_lead_2)
            self.assertEqual(call_count["n"], before)

            # 4) Multilingual DPO still blocked
            self.assertIsNone(
                PR._independently_supported_ai_person(
                    "Nemitz GmbH Kontakt: Lukas Novak, Pověřenec pro ochranu osobních údajů.",
                    cust,
                    "https://nemitzgmbh.de/kontakt",
                    {"name": "Lukas Novak", "job_title": "Pověřenec"},
                )
            )

    def test_t4_inbound_hidden_email_pre_guard_blocks_reply_draft(self) -> None:
        import email_ai_service as EAS
        import gemini_decision_engine as GDEC

        conn, db_path = _make_test_db()
        try:
            now = "2026-12-08 17:00:00"
            conn.execute(
                "INSERT INTO customers(id,name,norm_name,country,status,created_at,updated_at) VALUES('CUS-9001','Test Buyer Co','test buyer co','Germany','new',?,?)",
                (now, now),
            )
            conn.execute(
                """INSERT INTO email_inbound
                   (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,from_name,from_addr,to_json,subject,body_text,received_at_bj,kind,match_status,match_method,customer_id,created_at,updated_at)
                   VALUES('INB-9001','INBOX',1,9001,'<msg-9001@alibaba.com>','msg-9001@alibaba.com','Alibaba','feedback@email.alibaba.com','["alex@lanjingchemical.com"]',
                          'Alibaba Inquiry Notification: UV-326 request',
                          'Email address of this buyer is hidden, please do not reply in email directly.',
                          ?,'reply','applied','manual','CUS-9001',?,?)""",
                (now, now, now),
            )
            conn.commit()

            fake_hidden = {
                "answers": {
                    "message_category": {
                        "type": "choice",
                        "choice": "platform_hidden_email_notice",
                        "confidence": 0.99,
                        "probabilities": {"platform_hidden_email_notice": 0.99},
                    },
                    "is_platform_hidden_email": {"type": "noul", "noul": 0.98},
                    "buyer_intent": {"type": "choice", "choice": "request_quote", "confidence": 0.90},
                    "purchase_signal": {"type": "score", "score": 2.4},
                },
                "usage": {"total_input_tokens": 220},
                "_latency_ms": 1100,
            }
            with mock.patch.object(GDEC, "available", return_value=True), \
                 mock.patch.object(GDEC, "evaluate", return_value=fake_hidden), \
                 mock.patch("ai_writing_correspondence_adapter.generate", side_effect=AssertionError("Full LLM must not run on hidden-email notice")):
                res = EAS.analyze_inbound(conn, "INB-9001", create_draft=True)
            self.assertTrue(res["blocked_by_decision_engine"])
            self.assertFalse(res["created_draft"])
            self.assertEqual(res["block_reason"], "platform_hidden_email_no_direct_reply")
            row = conn.execute("SELECT provider, model, status FROM email_reply_analysis WHERE inbound_id='INB-9001'").fetchone()
            self.assertEqual(row["provider"], "gemini_decision")
            self.assertEqual(row["model"], "gemini-decision-1")
            self.assertEqual(row["status"], "needs_review")
        finally:
            conn.close()
            db_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
