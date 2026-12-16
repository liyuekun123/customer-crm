"""End-to-end integration tests for 2026-12-13 Intel/Buyer-Hunt upgrades:

- F1/F10: restart-safe search_usage_ledger + Serper-first intel_search_gateway + localized queries
- F2: Vietnamese/Romanian extended Latin + family-first name parsing & peer template alignment
- F3: prospect_evidence projection in first_touch_evidence_brief + V2 ledger support in prepare_copy_context
- F5/F6/F7: dead status cleanup, audit-only disposition spend block, role taxonomy alignment
- F8: non-first-party/PDF named verifier requires verbatim stored excerpt
- F9: Hunter enrich_domain_contacts records shared domain_b2b audit + pattern
- F11: short domain brand resolution + exponential identity_hold backoff
- F13: catch-all literal official-page email rescue + QEV _contact_evidence
- AI-first structured staff extractor (Interactions API schema + deterministic verbatim grounding)
- S3: R6 "public-mailbox decision-maker addressing" uplift end-to-end waterfall
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import contact_identity_policy as CIP
import crm_contact_research_service as CCR
import decision_maker_uplift_service as R6
import first_touch_evidence_brief as BRIEF
import hunter_discover_ai_service as HDAI
import intel_search_gateway as SGW
import lanjing_contact_research_context as LCRC
import lanjing_procurement_contact_research_service as PROC
import lanjing_verified_research_outreach_service as VRO
import official_staff_ai_extractor as AISTAFF
import procurement_b2b_email_finder_service as B2B
import procurement_email_pattern_qev_service as PQ
import procurement_enrichment_hints as HINTS
import quickemailverification_service as QEV
import search_usage_ledger as LEDGER
from db import init_db, now_str


class IntelBuyerHuntUpgradesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_intel_upgrades.db"
        self.ledger_path = Path(self._tmp.name) / "search_ledger.json"
        self._orig_ledger_env = os.environ.get(LEDGER.LEDGER_PATH_ENV)
        os.environ[LEDGER.LEDGER_PATH_ENV] = str(self.ledger_path)
        self.conn = self._open_conn()
        init_db(self.conn)
        HINTS.ensure_schema(self.conn)
        QEV.ensure_schema(self.conn)
        PROC.ensure_schema(self.conn)
        self.conn.commit()
        # Clear AI extractor LRU cache & cooldown between tests
        with AISTAFF._LOCK:
            AISTAFF._CACHE.clear()
        AISTAFF._COOLDOWN_UNTIL = 0.0

    def tearDown(self):
        try:
            self.conn.close()
        finally:
            if self._orig_ledger_env is None:
                os.environ.pop(LEDGER.LEDGER_PATH_ENV, None)
            else:
                os.environ[LEDGER.LEDGER_PATH_ENV] = self._orig_ledger_env
            self._tmp.cleanup()

    def _open_conn(self):
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    # ── F1 & F10: persistent ledger + Serper-first gateway + localized queries ──

    def test_search_usage_ledger_persists_and_enforces_cap(self):
        self.assertTrue(LEDGER.reserve("serper", cap=2, purpose="linkedin"))
        self.assertTrue(LEDGER.reserve("serper", cap=2, purpose="r6_uplift"))
        self.assertFalse(LEDGER.reserve("serper", cap=2, purpose="procurement"))
        used = LEDGER.used_today("serper")
        self.assertEqual(used, {"linkedin": 1, "r6_uplift": 1})

    def test_intel_search_gateway_prefers_serper_then_falls_back(self):
        serper_hits = [
            {"title": "Acme Plastik", "url": "https://acme.de/team", "description": "Einkauf", "provider": "serper_google"}
        ]
        with patch("linkedin_public_research_service.serper_configured", return_value=True), \
             patch("linkedin_public_research_service.serper_search", return_value=serper_hits) as m_serp, \
             patch("prospect_web_search.search") as m_keyless:
            rows = SGW.search("Acme Plastik Einkauf", 5, country="德国", purpose="procurement")
            self.assertEqual(len(rows), 1)
            self.assertTrue(SGW.served_by_serper(rows))
            m_serp.assert_called_once()
            m_keyless.assert_not_called()

        # When Serper returns empty, cleanly fall back to keyless
        with patch("linkedin_public_research_service.serper_configured", return_value=True), \
             patch("linkedin_public_research_service.serper_search", return_value=[]), \
             patch("prospect_web_search.search", return_value=[{"url": "https://acme.de", "provider": "bing_html"}]) as m_keyless:
            rows = SGW.search("Acme Plastik", 5, country="德国", purpose="procurement")
            self.assertEqual(len(rows), 1)
            self.assertFalse(SGW.served_by_serper(rows))
            m_keyless.assert_called_once()

    def test_localized_procurement_queries_include_native_terms(self):
        tr = dict(PROC.queries({"name": "Anadolu Plastik A.S.", "country": "土耳其"}))
        self.assertIn("satın alma", tr["purchase_roles"])
        vn = dict(PROC.queries({"name": "Saigon Polymer Co., Ltd.", "country": "越南"}))
        self.assertIn("mua hàng", vn["purchase_roles"])
        kr = dict(PROC.queries({"name": "Hanguk Chem Co., Ltd.", "country": "韩国"}))
        self.assertIn("구매", kr["purchase_roles"])

    # ── F2: Vietnamese/Romanian extended Latin + family-first templates ──

    def test_vietnamese_and_korean_family_first_name_parsing_and_templates(self):
        self.assertEqual(PQ.parse_person_name("Nguyễn Văn An"), ("nguyen", "an"))
        self.assertEqual(PQ.parse_person_name("Trần Thị Mai"), ("tran", "mai"))
        self.assertEqual(PQ.parse_person_name("Đặng Phương"), ("dang", "phuong"))
        self.assertEqual(PQ.parse_person_name("Ștefan Popescu"), ("stefan", "popescu"))
        self.assertIsNone(PQ.parse_person_name("홍길동"))

        # Family-first matching and rendering stay aligned
        tmpl = PQ.match_peer_template("Nguyễn Văn An", "an.nguyen@saigonpoly.vn", "saigonpoly.vn")
        self.assertEqual(tmpl, "first.last")
        rendered = PQ.render_candidate_emails("Trần Thị Mai", tmpl, "saigonpoly.vn")
        self.assertEqual(rendered[0], "mai.tran@saigonpoly.vn")
        self.assertIn("tran.mai@saigonpoly.vn", rendered)

    # ── F3: prospect_evidence projection + V2 ledger compatibility ──

    def test_brief_projects_prospect_evidence_and_v2_ledger_unlocks_options(self):
        ts = now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,source_primary,excluded,created_at,updated_at) "
            "VALUES('CUS-F3','PolyPipe GmbH','polypipe.example','德国','Prospect Discovery',0,?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO prospect_candidates(id,company_name,domain,crm_customer_id,discovery_status,created_at,updated_at) "
            "VALUES('PRO-F3','PolyPipe GmbH','polypipe.example','CUS-F3','promoted_to_crm',?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO prospect_evidence(id,candidate_id,product_code,evidence_type,source_url,raw_text,observed_at,created_at) "
            "VALUES('PEV-1','PRO-F3',NULL,'website_page','https://polypipe.example/products',"
            "'PolyPipe GmbH manufactures HDPE pipes and polyethylene masterbatches for pressure extrusion.',?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO prospect_evidence(id,candidate_id,product_code,evidence_type,source_url,raw_text,observed_at,created_at) "
            "VALUES('PEV-2','PRO-F3','AO-1010','website_product_match','https://polypipe.example/products',?,?,?)",
            (json.dumps({"match_type": "strong", "matched_terms": ["HDPE", "pipes"], "reason": "official HDPE pipe line"}), ts, ts),
        )
        self.conn.commit()

        brief = BRIEF.from_research(self.conn, "CUS-F3", "polypipe.example")
        self.assertEqual(brief["source_quality"], "application_evidence")
        self.assertIn("HDPE", brief["application_terms"])
        self.assertTrue(any(o["code"] == "AO-1010" for o in brief["application_fit_products"]))

        # Also verify V2 ledger shape passes prepare_copy_context URL check
        self.conn.execute(
            "INSERT INTO products(code,name,category) VALUES('AO-1010','Antioxidant 1010','抗氧剂')"
        )
        self.conn.commit()
        prepared = VRO.prepare_copy_context(
            self.conn,
            {"id": "CUS-F3", "name": "PolyPipe GmbH", "domain": "polypipe.example", "country": "德国"},
            {"id": "CON-F3", "email": "buyer@polypipe.example", "name": "Anna Weber", "role": "Purchasing Manager"},
            historical={},
            warm_context={
                "evidence": [{
                    "dimension": "business",
                    "source_url": "https://polypipe.example/products",
                    "excerpt": "HDPE pipes extrusion",
                    "verification": "independently_fetched_exact_quote",
                }],
                "official_application_terms": ["HDPE", "pipes"],
                "application_fit_products": [{
                    "code": "AO-1010",
                    "application_terms": ["HDPE", "pipes"],
                    "match_type": "strong",
                    "source_url": "https://polypipe.example/products",
                    "basis": "application_fit_not_customer_purchase",
                }],
            },
        )
        ctx = prepared[0]
        self.assertTrue(any(p.get("code") == "AO-1010" for p in (ctx.get("application_fit_options") or [])))

    # ── F6 & F7: audit-only disposition block + unified role priority ──

    def test_f6_unattributable_dispositions_never_enter_spendable_hints(self):
        queries_json = json.dumps([
            {
                "category": "ai_live_public_source",
                "candidate_dispositions": [
                    {"name": "Ghost Person", "reported_role": "Purchasing Manager",
                     "disposition": "audit_only_unattributed", "source_url": "https://bad.example"},
                    {"name": "Broken Url", "reported_role": "Buyer",
                     "disposition": "rejected_invalid_source_url", "source_url": "not-a-url"},
                    {"name": "Maria Conti", "reported_role": "Purchasing Manager",
                     "disposition": "original_person_source_confirmed", "source_url": "https://ok.example/team"},
                ],
            }
        ])
        raw = HINTS._iter_research_raw_hints(queries_json)
        names = [r["name"] for r in raw]
        self.assertEqual(names, ["Maria Conti"])

    def test_f7_production_rd_and_multilingual_roles_recognized_everywhere(self):
        self.assertEqual(PQ._role_rank({"role": "Plant Manager", "role_class": "生产"}), 3)
        self.assertEqual(PQ._role_rank({"role": "R&D Head", "role_class": "R&D"}), 2)
        self.assertIn("技术研发", CCR._ACTIONABLE_ROLE_CLASSES)
        self.assertEqual(CIP._decision_maker_tier({"role": "Satın Alma Müdürü", "role_class": ""}), 1)
        self.assertEqual(CIP._decision_maker_tier({"role": "Leiter Einkauf", "role_class": ""}), 1)
        self.assertEqual(CIP._decision_maker_tier({"role": "Trưởng phòng Mua hàng", "role_class": ""}), 1)
        self.assertEqual(CIP._decision_maker_tier({"role": "Polymer Engineer", "role_class": "技术研发"}), 3)
        self.assertEqual(CIP._decision_maker_tier({"role": "Production Supervisor", "role_class": "生产"}), 3)
        self.assertEqual(CIP._decision_maker_tier({"role": "Plant Director", "role_class": "生产"}), 2)

    # ── F8: non-first-party/PDF named verifier requires verbatim stored excerpt ──

    def test_f8_non_first_party_pdf_without_literal_excerpt_never_verifies(self):
        ts = now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,excluded,created_at,updated_at) "
            "VALUES('CUS-F8','Plastix Corp','plastix.example','印度',0,?,?)",
            (ts, ts),
        )
        # Missing email in notes -> MUST fail even though MX returns ok
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,verify_result,notes) "
            "VALUES('CON-F8-BAD','CUS-F8','Raj Patel','Purchase Head','采购','raj@plastix.example',0,"
            "'External Agent API:public_procurement_research:https://assoc.org/roster.pdf','待核验',"
            "'证据等级：已读取源页面\\n摘录：Plastix Corp directory listing without address')",
        )
        # Contains exact name + email in stored excerpt -> allowed to verify via MX
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,verify_result,notes) "
            "VALUES('CON-F8-OK','CUS-F8','Amit Shah','Purchase Head','采购','amit@plastix.example',0,"
            "'External Agent API:public_procurement_research:https://assoc.org/roster.pdf','待核验',"
            "'证据等级：已读取源页面\\n摘录：Plastix Corp Amit Shah Purchase Head amit@plastix.example')",
        )
        self.conn.commit()
        res = PROC.verify_pending_named_for_generic_review(
            self.conn,
            fetch_fn=lambda u, c: "",
            check_fn=lambda e, check_mx=True: {"result": "通过", "mx_status": "ok"},
            limit=5,
        )
        self.assertEqual(res["verified"], 1)
        bad_row = self.conn.execute("SELECT verify_result, verify_note FROM contacts WHERE id='CON-F8-BAD'").fetchone()
        ok_row = self.conn.execute("SELECT verify_result FROM contacts WHERE id='CON-F8-OK'").fetchone()
        self.assertEqual(bad_row["verify_result"], "待核验")
        self.assertIn("non_first_party_source_without_stored_literal_excerpt", bad_row["verify_note"])
        self.assertEqual(ok_row["verify_result"], "通过")

    # ── F11: short domain brand identity resolution ──

    def test_f11_short_domain_brand_resolves_by_whole_word_or_initials(self):
        r1 = LCRC.official_alias(
            {"domain": "kpc.co.kr"},
            [{"url": "https://kpc.co.kr/about", "text": "About Korea Polymer Chemicals Ltd. Since 1995."}],
        )
        self.assertEqual(r1["status"], "official_alias_for_research")
        self.assertIn("Korea Polymer Chemicals", r1["name"])
        # Unrelated company name must still stay unresolved
        r2 = LCRC.official_alias(
            {"domain": "abc.co.kr"},
            [{"url": "https://abc.co.kr/about", "text": "About Zenith Plastics Industries."}],
        )
        self.assertEqual(r2["status"], "identity_unresolved")

    # ── F13: catch-all literal official email rescue + QEV gate ──

    def test_f13_catchall_rescues_literal_official_email_and_passes_qev_gate(self):
        ts = now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,source_primary,excluded,created_at,updated_at) "
            "VALUES('CUS-CA','EuroComp GmbH','eurocomp.example','德国','Prospect Discovery',0,?,?)",
            (ts, ts),
        )
        self.conn.commit()
        official_html = (
            "<html><body><h1>EuroComp GmbH Team</h1>"
            "<p>Stefan Klein - Head of Purchasing - s.klein@eurocomp.example</p></body></html>"
        )
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), \
             patch.object(QEV, "configured", return_value=True):
            res = B2B.run_batch(
                limit=2,
                customer_id="CUS-CA",
                conn_factory=self._open_conn,
                hunter_domain_transport=lambda d, k: {
                    "data": {
                        "pattern": "{f}.{last}",
                        "accept_all": True,
                        "emails": [{
                            "value": "s.klein@eurocomp.example",
                            "first_name": "Stefan",
                            "last_name": "Klein",
                            "position": "Head of Purchasing",
                            "confidence": 92,
                            "sources": [{"uri": "https://eurocomp.example/team"}],
                        }],
                    }
                },
                qev_transport=lambda e, _k=None: {
                    "email": e, "result": "valid", "accept_all": True,
                    "disposable": False, "safe_to_send": False, "success": "true",
                },
                mx_resolver=lambda _e: ("ok", 1),
                source_fetcher=lambda _u: official_html,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["verified_contacts"]), 1)
        row = self.conn.execute(
            "SELECT * FROM contacts WHERE customer_id='CUS-CA' AND email='s.klein@eurocomp.example'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(str(row["source"]).startswith("Agent官网研究:https://eurocomp.example/team"))
        # Verify QEV assess_cached recognizes it as official_exact_address on catch-all
        qev_row = self.conn.execute(
            "SELECT * FROM crm_qev_verifications WHERE email='s.klein@eurocomp.example'"
        ).fetchone()
        verdict = QEV.assess_cached(
            self.conn, qev_row, "s.klein@eurocomp.example",
            customer_id="CUS-CA", contact_id=row["id"],
        )
        self.assertTrue(verdict["allowed"], verdict)
        self.assertEqual(verdict.get("evidence"), "official_exact_address")

    # ── AI-first structured staff extraction + verbatim grounding ──

    def test_ai_staff_extractor_multilingual_and_rejects_hallucinations(self):
        page_text = (
            "Kunststoffwerke Nord GmbH - Impressum & Team. "
            "Vertreten durch Geschäftsführer: Dr. Hans Müller. "
            "Leiter Einkauf: Petra Schmidt (p.schmidt@kwnord.example). "
            "Export Sales Manager: Tom Sales (sales@kwnord.example). "
            "Former Managing Director (retired 2021): Klaus Alt."
        )
        fake_interaction = {
            "id": "int_test_1",
            "usage": {"total_input_tokens": 410, "total_output_tokens": 180, "total_thought_tokens": 0},
            "steps": [{
                "type": "model_output",
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "people": [
                            {
                                "name": "Hans Müller",
                                "job_title": "Geschäftsführer",
                                "role_bucket": "owner_exec",
                                "email": "fake.guessed@kwnord.example",  # NOT on page -> must be stripped!
                                "is_former": False,
                                "excerpt": "Vertreten durch Geschäftsführer: Dr. Hans Müller.",
                            },
                            {
                                "name": "Petra Schmidt",
                                "job_title": "Leiter Einkauf",
                                "role_bucket": "procurement",
                                "email": "p.schmidt@kwnord.example",  # LITERAL on page -> kept!
                                "is_former": False,
                                "excerpt": "Leiter Einkauf: Petra Schmidt (p.schmidt@kwnord.example).",
                            },
                            {
                                "name": "Invented Ghost",  # Hallucinated -> MUST reject!
                                "job_title": "Purchasing Manager",
                                "role_bucket": "procurement",
                                "email": "",
                                "is_former": False,
                                "excerpt": "Purchasing Manager: Invented Ghost",
                            },
                            {
                                "name": "Tom Sales",  # Sales -> MUST reject!
                                "job_title": "Export Sales Manager",
                                "role_bucket": "commercial_sales",
                                "email": "sales@kwnord.example",
                                "is_former": False,
                                "excerpt": "Export Sales Manager: Tom Sales",
                            },
                            {
                                "name": "Klaus Alt",  # Former -> MUST reject!
                                "job_title": "Managing Director",
                                "role_bucket": "owner_exec",
                                "email": "",
                                "is_former": True,
                                "excerpt": "Former Managing Director (retired 2021): Klaus Alt.",
                            },
                        ]
                    }),
                }],
            }],
        }
        people = AISTAFF.extract_staff_from_page(
            page_text,
            company_name="Kunststoffwerke Nord GmbH",
            domain="kwnord.example",
            source_url="https://kwnord.example/impressum",
            transport=lambda _payload: fake_interaction,
        )
        by_name = {p["name"]: p for p in people}
        self.assertEqual(set(by_name.keys()), {"Hans Müller", "Petra Schmidt"})
        self.assertIsNone(by_name["Hans Müller"]["email"])
        self.assertEqual(by_name["Hans Müller"]["role_class"], "管理层")
        self.assertEqual(by_name["Petra Schmidt"]["email"], "p.schmidt@kwnord.example")
        self.assertEqual(by_name["Petra Schmidt"]["role_class"], "采购")
        st = AISTAFF.public_stats()
        self.assertEqual(st["model"], "gemini-3.5-flash-lite")
        self.assertGreaterEqual(st["total_input_tokens"], 410)
        self.assertGreaterEqual(st["total_output_tokens"], 180)

    # ── S3: R6 Decision-Maker Uplift end-to-end ──

    def test_r6_uplift_end_to_end_upgrades_r7_to_r6_single_priority_person(self):
        ts = now_str()
        # R7 German compounder: only info@ available, no decision-maker yet
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,lifecycle_state,owner_user_id,excluded,created_at,updated_at) "
            "VALUES('CUS-R7-DE','RheinPlast GmbH','rheinplast.example','德国','contacted','usr_alex',0,?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,is_primary,is_do_not_send,source,verify_result) "
            "VALUES('CON-R7-INFO','CUS-R7-DE','','','general','info@rheinplast.example','general',1,0,'Agent官网研究:https://rheinplast.example/contact','通过')",
        )
        # Banned Russian entity: MUST be ignored by R6 uplift
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,lifecycle_state,owner_user_id,excluded,created_at,updated_at) "
            "VALUES('CUS-R7-RU','MosPlast OOO','mosplast.ru','俄罗斯','contacted','usr_alex',0,?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,is_primary,is_do_not_send,source,verify_result) "
            "VALUES('CON-RU-INFO','CUS-R7-RU','','','general','info@mosplast.ru','general',1,0,'test','通过')",
        )
        self.conn.commit()

        summary_before = R6.r6_baseline_summary(self.conn, owner_user_id="usr_alex")
        self.assertEqual(summary_before["route_counts"]["R7"], 2)
        # Only German customer is eligible; Russian entity excluded
        self.assertEqual([c["customer_id"] for c in summary_before["r7_candidates"]], ["CUS-R7-DE"])

        def fake_fetch(url):
            if url.rstrip("/").endswith("/impressum"):
                return (
                    "RheinPlast GmbH Impressum. "
                    "Geschäftsführer: Lukas Weber. "
                    "Leiter Einkauf: Sabine Hoffmann."
                )
            return ""

        def fake_ai(_payload):
            return {
                "steps": [{
                    "type": "model_output",
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "people": [
                                {
                                    "name": "Lukas Weber",
                                    "job_title": "Geschäftsführer",
                                    "role_bucket": "owner_exec",
                                    "email": "",
                                    "is_former": False,
                                    "excerpt": "Geschäftsführer: Lukas Weber.",
                                },
                                {
                                    "name": "Sabine Hoffmann",
                                    "job_title": "Leiter Einkauf",
                                    "role_bucket": "procurement",
                                    "email": "",
                                    "is_former": False,
                                    "excerpt": "Leiter Einkauf: Sabine Hoffmann.",
                                },
                            ]
                        }),
                    }],
                }]
            }

        # Dry run writes nothing
        dry = R6.run_batch(
            limit=3, owner_user_id="usr_alex", dry_run=True, use_serper=False,
            conn_factory=self._open_conn, fetch_fn=fake_fetch, ai_transport=fake_ai,
        )
        self.assertEqual(dry["uplifted_r6"], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-R7-DE'").fetchone()[0], 1
        )

        # Real run persists grounded decision-makers and upgrades R7 -> R6
        real = R6.run_batch(
            limit=3, owner_user_id="usr_alex", dry_run=False, use_serper=False,
            conn_factory=self._open_conn, fetch_fn=fake_fetch, ai_transport=fake_ai,
        )
        self.assertEqual(real["uplifted_r6"], 1)
        self.assertFalse(real["sent"])
        self.assertFalse(real["outbound_created"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

        # Verify CIP.recipient_context now addresses SINGLE highest-priority person (Procurement > CEO!)
        all_contacts = [
            dict(r)
            for r in self.conn.execute("SELECT * FROM contacts WHERE customer_id='CUS-R7-DE'").fetchall()
        ]
        info_contact = next(c for c in all_contacts if c["id"] == "CON-R7-INFO")
        rc = CIP.recipient_context(info_contact, customer_contacts=all_contacts, company_name="RheinPlast GmbH")
        self.assertTrue(rc["direct_to_person"])
        self.assertEqual(rc["target_person_name"], "Sabine Hoffmann")
        self.assertEqual(rc["addressed_person_source"], "customer_decision_maker")

        # Cooldown prevents immediate re-selection
        summary_after = R6.r6_baseline_summary(self.conn, owner_user_id="usr_alex")
        self.assertEqual(summary_after["route_counts"]["R6"], 1)
        self.assertEqual(summary_after["r7_eligible_count"], 0)

    def test_r6_uplift_stage0_referral_and_stage2_serper_site(self):
        ts = now_str()
        # Customer 1: has a confirmed referral_detection row -> Stage 0 upgrades with 0 fetches
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,lifecycle_state,owner_user_id,excluded,created_at,updated_at) "
            "VALUES('CUS-REF','PoliPlast S.r.l.','poliplast.example','意大利','contacted','usr_alex',0,?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,is_primary,is_do_not_send,source,verify_result) "
            "VALUES('CON-REF-INFO','CUS-REF','','','general','info@poliplast.example','general',1,0,'test','通过')",
        )
        self.conn.execute(
            "INSERT INTO referral_detection(id,customer_id,source_channel,fingerprint,referred_name,referred_role,status,evidence_json,created_at,updated_at) "
            "VALUES('REF-1','CUS-REF','email','fp-ref-1','Marco Conti','Responsabile Acquisti','recorded',?,?,?)",
            (json.dumps({"excerpt": "Please contact Marco Conti, Responsabile Acquisti."}), ts, ts),
        )
        # Customer 2: normal paths return empty -> Stage 2 site:<domain> finds /leadership-board
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,lifecycle_state,owner_user_id,excluded,created_at,updated_at) "
            "VALUES('CUS-SERP','Anatolia Polymer A.S.','anatoliapoly.example','土耳其','contacted','usr_alex',0,?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,is_primary,is_do_not_send,source,verify_result) "
            "VALUES('CON-SERP-INFO','CUS-SERP','','','general','info@anatoliapoly.example','general',1,0,'test','通过')",
        )
        self.conn.commit()

        r_ref = R6.uplift_customer(
            self.conn, "CUS-REF", use_serper=False,
            fetch_fn=lambda _u: (_ for _ in ()).throw(AssertionError("should not fetch")),
        )
        self.conn.commit()
        self.assertEqual(r_ref["status"], "uplifted_r6")
        self.assertEqual(r_ref["winning_stage"], "internal_cache")
        self.assertEqual(r_ref["pages_fetched"], 0)
        self.assertEqual(r_ref["target_person"]["name"], "Marco Conti")

        r_serp = R6.uplift_customer(
            self.conn, "CUS-SERP", use_serper=True, max_pages=2,
            fetch_fn=lambda u: (
                "Anatolia Polymer A.S. Leadership: Satın Alma Müdürü Ayşe Demir."
                if u.endswith("/kurumsal-yonetim") else ""
            ),
            search_fn=lambda q, n: [
                {"url": "https://anatoliapoly.example/kurumsal-yonetim", "title": "Yönetim", "description": "Satın Alma"},
                {"url": "https://linkedin.com/in/ignored", "title": "Ignored third party", "description": ""},
            ],
            ai_transport=lambda _p: {
                "steps": [{
                    "type": "model_output",
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "people": [{
                                "name": "Ayşe Demir",
                                "job_title": "Satın Alma Müdürü",
                                "role_bucket": "procurement",
                                "email": "",
                                "is_former": False,
                                "excerpt": "Satın Alma Müdürü Ayşe Demir.",
                            }]
                        }),
                    }],
                }]
            },
        )
        self.conn.commit()
        self.assertEqual(r_serp["status"], "uplifted_r6")
        self.assertEqual(r_serp["winning_stage"], "serper_site")
        self.assertEqual(r_serp["target_person"]["name"], "Ayşe Demir")

    def test_f9_hunter_enrich_records_domain_b2b_audit_and_pattern(self):
        ts = now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,excluded,created_at,updated_at) "
            "VALUES('CUS-F9','NordicPlast AB','nordicplast.example','德国',0,?,?)",
            (ts, ts),
        )
        self.conn.commit()
        with patch.object(HDAI, "_hunter_api_key", return_value="fake-key"), \
             patch.object(HDAI, "quota_snapshot", return_value={"ok": True}):
            res = HDAI.enrich_domain_contacts(
                self.conn,
                domain="nordicplast.example",
                customer_id="CUS-F9",
                domain_transport=lambda d, lim, k: {
                    "data": {"organization": "NordicPlast AB", "country": "DE", "pattern": "{first}.{last}", "accept_all": False, "emails": []}
                },
                conn_factory=self._open_conn,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(HINTS.get_observed_hunter_pattern(self.conn, "CUS-F9", "nordicplast.example"), "first.last")
        attempts = HINTS.get_attempts(self.conn, "CUS-F9", "nordicplast.example")
        self.assertTrue(any(a["stage"] == "domain_b2b" and a["candidate_key"] == "*" for a in attempts))

    def test_f13_qev_recognizes_verified_procurement_first_party_on_catchall(self):
        ts = now_str()
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,country,excluded,created_at,updated_at) "
            "VALUES('CUS-QEV13','AlphaPlast','alphaplast.example','德国',0,?,?)",
            (ts, ts),
        )
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,verify_result,email_mx,verified_at,verify_note,notes) "
            "VALUES('CON-QEV13','CUS-QEV13','Jonas Berg','Purchasing Manager','采购','j.berg@alphaplast.example',0,"
            "'External Agent API:public_procurement_research:https://alphaplast.example/team','通过',1,?,'current_first_party_named_role_and_mx_verified',"
            "'证据等级：已读取源页面\\n摘录：Jonas Berg Purchasing Manager j.berg@alphaplast.example')",
            (ts,),
        )
        self.conn.execute(
            "INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,valid_until,updated_at,safe_to_send,accept_all,role_email,disposable) "
            "VALUES('j.berg@alphaplast.example','verified','valid',?,'2099-01-01 00:00:00',?,0,1,0,0)",
            (ts, ts),
        )
        self.conn.commit()
        qrow = self.conn.execute("SELECT * FROM crm_qev_verifications WHERE email='j.berg@alphaplast.example'").fetchone()
        v = QEV.assess_cached(self.conn, qrow, "j.berg@alphaplast.example", customer_id="CUS-QEV13", contact_id="CON-QEV13")
        self.assertTrue(v["allowed"], v)
        self.assertEqual(v.get("evidence"), "official_exact_address")

    def test_p0_impressum_statutory_extraction_legal_cleanup_and_site_query(self):
        # 1) Country-aware fallbacks include German /impressum, Italian /chi-siamo/, Spanish /aviso-legal/
        de_urls = PROC._official_legal_and_team_fallbacks("lifocolor.de", "德国")
        self.assertIn("https://lifocolor.de/impressum", de_urls)
        it_urls = PROC._official_legal_and_team_fallbacks("eurocompound.it", "意大利")
        self.assertIn("https://eurocompound.it/chi-siamo/", it_urls)
        es_urls = PROC._official_legal_and_team_fallbacks("papeleriaraquel.es", "西班牙")
        self.assertIn("https://papeleriaraquel.es/aviso-legal/", es_urls)

        # 2) LEGAL strips S.r.l. & GmbH & Co. KG cleanly + site:<domain> query present
        q_it = dict(PROC.queries({"name": "Eurocompound S.r.l.", "country": "意大利", "domain": "eurocompound.it"}))
        self.assertNotIn("S r l", q_it["purchase_roles"])
        self.assertIn("site:eurocompound.it", q_it["purchase_department"])
        q_de = dict(PROC.queries({"name": "Lifocolor Farben GmbH & Co. KG", "country": "德国", "domain": "lifocolor.de"}))
        self.assertIn("site:lifocolor.de", q_de["purchase_department"])

        # 3) Deterministic statutory Role:Name extraction on fetched official /impressum page (with umlauts)
        impressum_text = (
            "Impressum — Lifocolor Farben GmbH & Co. KG. "
            "Vertretungsberechtigte Geschäftsführer: Dr. Martin Schröder, "
            "Einkaufsleiter: Stefan Müller s.mueller@lifocolor.de. "
            "Registergericht Coburg."
        )
        leads = PROC._extract_name_role_pairs(
            impressum_text,
            {"name": "Lifocolor Farben GmbH & Co. KG", "domain": "lifocolor.de", "country": "德国"},
            "https://lifocolor.de/impressum",
            fetched=True,
            category="first_party_or_known_source",
        )
        names = {l["name"]: l for l in leads}
        self.assertIn("Martin Schröder", names)
        self.assertEqual(names["Martin Schröder"]["role_class"], "管理层")
        self.assertIn("Stefan Müller", names)
        self.assertEqual(names["Stefan Müller"]["role_class"], "采购")
        self.assertEqual(names["Stefan Müller"]["email"], "s.mueller@lifocolor.de")


if __name__ == "__main__":
    unittest.main()
