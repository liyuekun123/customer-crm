"""End-to-end tests for the unified procurement enrichment pipeline:
AI research hints (LinkedIn/Impressum/403) -> Hunter Domain & Person B2B ->
Non-catch-all Pattern+QEV (with German umlauts) -> V3 pre-write gate.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db
import lanjing_procurement_contact_research_service as PR
import procurement_b2b_email_finder_service as B2B
import procurement_email_pattern_qev_service as PQ
import procurement_enrichment_hints as HINTS
import prospect_procurement_first_v3 as PF
import quickemailverification_service as QEV
import shared_business_transport as SBT


class ProcurementEnrichmentPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db_path = self.tmp.name
        self._old_db = os.environ.get("CRM_DB")
        self._old_engine = os.environ.get("CRM_DB_ENGINE")
        self._old_company = os.environ.get("CRM_ACTIVE_COMPANY")
        self._old_v3 = os.environ.get(PF.FLAG)
        os.environ["CRM_DB"] = self.db_path
        os.environ["CRM_DB_ENGINE"] = "sqlite"
        os.environ["CRM_ACTIVE_COMPANY"] = "LANJING"
        os.environ[PF.FLAG] = "1"
        db.DB_PATH = self.db_path
        db.init_db()
        self.conn = db.get_conn()
        QEV.ensure_schema(self.conn)
        HINTS.ensure_schema(self.conn)
        self._ensure_prospect_tables()
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)
        for k, v in (
            ("CRM_DB", self._old_db),
            ("CRM_DB_ENGINE", self._old_engine),
            ("CRM_ACTIVE_COMPANY", self._old_company),
            (PF.FLAG, self._old_v3),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _conn_factory(self):
        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        return c

    def _ensure_prospect_tables(self):
        self.conn.execute("""CREATE TABLE IF NOT EXISTS crm_procurement_research (
            customer_id TEXT PRIMARY KEY, version TEXT, status TEXT,
            attempt_count INTEGER DEFAULT 1, next_due_at TEXT,
            queries_json TEXT, findings_json TEXT, covered_sources_json TEXT,
            last_error TEXT, created_at TEXT, updated_at TEXT
        )""")

    def _seed_prospect_customer(
        self,
        *,
        cid: str,
        pid: str,
        name: str,
        domain: str,
        country: str,
        info_email: str,
        info_accept_all: int,
        hints: list[dict] | None = None,
    ):
        ts = db.now_str()
        self.conn.execute(
            """INSERT INTO customers (id, name, country, domain, priority, status, source_primary, source_ref, excluded, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'A', '待开发', 'Prospect Discovery', ?, 0, ?, ?)""",
            (cid, name, country, domain, pid, ts, ts),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates (id, company_name, domain, website, country, crm_customer_id, discovery_status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'promoted_to_crm', ?, ?)""",
            (pid, name, domain, f"https://{domain}/", country, cid, ts, ts),
        )
        self.conn.execute(
            """INSERT INTO contacts (id, customer_id, role_class, email, email_type, is_primary, is_do_not_send, source, verified_at, email_mx, verify_result, verify_note, notes)
               VALUES (?, ?, 'general', ?, 'general', 1, 0, 'Prospect Discovery / company_homepage', ?, 1, '通过', 'MX 可达', ?)""",
            (f"CON-{cid[-4:]}", cid, info_email, ts, f"Prospect {pid} / https://{domain}/"),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts (id, candidate_id, role_type, email, source_type, source_url, source_text, confidence, verification_status, created_at, updated_at)
               VALUES (?, ?, 'general', ?, 'company_homepage', ?, ?, 0.8, 'accepted', ?, ?)""",
            (f"PC-{cid[-4:]}", pid, info_email, f"https://{domain}/", f"Contact us: {info_email}", ts, ts),
        )
        self.conn.execute(
            """INSERT INTO crm_qev_verifications (email, status, verdict, accept_all, disposable, safe_to_send, updated_at)
               VALUES (?, 'uncertain', 'valid', ?, 0, 0, ?)""",
            (info_email, info_accept_all, ts),
        )
        queries = [
            {
                "category": "ai_live_public_source",
                "status": "completed",
                "results": 0,
                "unopened_research_hints": hints or [],
                "candidate_dispositions": [],
            }
        ]
        self.conn.execute(
            """INSERT INTO crm_procurement_research (customer_id, version, status, attempt_count, queries_json, findings_json, covered_sources_json, created_at, updated_at)
               VALUES (?, 'v3', 'done_no_buyer', 1, ?, '[]', '["ai_live_public_source"]', ?, ?)""",
            (cid, json.dumps(queries, ensure_ascii=False), ts, ts),
        )
        self.conn.commit()

    def test_short_3letter_company_name_and_multilingual_role_class(self):
        self.assertTrue(PR._company_mentioned("Anbieter: PCW GmbH Am Alten Celluloidwerk 7", "PCW GmbH"))
        self.assertEqual(PR._role_class("Geschäftsführer"), "管理层")
        self.assertEqual(PR._role_class("Leiter Einkauf & Materialwirtschaft"), "采购")
        self.assertEqual(PR._role_class("Leiter Forschung & Entwicklung"), "技术研发")
        self.assertEqual(PR._role_class("Presidente"), "管理层")

    def test_grounding_redirect_allowed_single_hop_only(self):
        grounding = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AUZIYQ12345"
        self.assertTrue(SBT.is_grounding_redirect(grounding))
        # One hop from Google grounding redirect to a normal public HTTPS site is allowed.
        p = SBT.validated_url("https://ats-pack.com/azienda/", root=grounding)
        self.assertEqual(p.hostname, "ats-pack.com")
        # Normal cross-host redirect remains strictly blocked.
        with self.assertRaises(ValueError):
            SBT.validated_url("https://other.example/page", root="https://ats-pack.com/")
        # Private IP literal remains strictly blocked even from grounding redirect.
        with self.assertRaises(ValueError):
            SBT.validated_url("https://127.0.0.1/admin", root=grounding)

    def test_german_umlaut_candidate_rendering(self):
        cands = PQ.render_candidate_emails("Daniel Müller", "f.last", "pcw.gmbh")
        self.assertIn("d.mueller@pcw.gmbh", cands)
        self.assertIn("d.muller@pcw.gmbh", cands)

    def test_e2e_hint_blocks_info_then_promotes_qev_verified_personal_email(self):
        self._seed_prospect_customer(
            cid="CUS-9101",
            pid="PRO-9101",
            name="PCW GmbH",
            domain="pcw.gmbh",
            country="德国",
            info_email="info@pcw.gmbh",
            info_accept_all=0,
            hints=[
                {
                    "name": "Daniel Müller",
                    "reported_role": "Geschäftsführer",
                    "source_url": "https://pcw.gmbh/impressum/",
                    "source_opened": True,
                    "model_excerpt_for_followup": "Vertreten durch: Daniel Müller | Geschäftsführer",
                }
            ],
        )
        # 1. With B2B/QEV configured, V3 MUST NOT release info@ prematurely!
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a_before = PF.assessment(self.conn, "CUS-9101")
        self.assertFalse(a_before["ready"])
        self.assertEqual(a_before["state"], "enrichment_pending")
        self.assertEqual(a_before["enrichment_pending"]["reason"], "domain_b2b_pending")

        # 2. Run B2B Finder (Hunter Domain Search returns pattern '{f}.{last}', person finder misses).
        def fake_domain(domain, api_key):
            return {"data": {"pattern": "{f}.{last}", "accept_all": False, "emails": []}}

        def fake_person(first, last, domain, api_key):
            return {"data": {"email": None, "score": 0}}

        def fake_qev(email, api_key=None):
            if email == "d.mueller@pcw.gmbh":
                return {
                    "email": email,
                    "result": "valid",
                    "reason": "accepted_email",
                    "accept_all": False,
                    "disposable": False,
                    "safe_to_send": True,
                    "success": "true",
                }
            return {
                "email": email,
                "result": "invalid",
                "reason": "rejected_email",
                "accept_all": False,
                "disposable": False,
                "safe_to_send": False,
                "success": "true",
            }

        res_b2b = B2B.run_batch(
            limit=5,
            customer_id="CUS-9101",
            conn_factory=self._conn_factory,
            hunter_domain_transport=fake_domain,
            hunter_transport=fake_person,
            qev_transport=fake_qev,
            mx_resolver=lambda _e: ("ok", 1),
        )
        self.assertTrue(res_b2b["ok"])
        self.assertEqual(len(res_b2b["domain_searches"]), 1)
        self.assertEqual(res_b2b["domain_searches"][0]["pattern"], "{f}.{last}")

        # Still pending pattern_qev before releasing info@.
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a_mid = PF.assessment(self.conn, "CUS-9101")
        self.assertFalse(a_mid["ready"])
        self.assertEqual(a_mid["state"], "enrichment_pending")
        self.assertEqual(a_mid["enrichment_pending"]["reason"], "pattern_qev_pending")

        # 3. Run Pattern+QEV (uses Hunter pattern '{f}.{last}' + umlaut 'd.mueller@pcw.gmbh' -> QEV valid!).
        res_pq = PQ.run_batch(
            limit=4,
            customer_id="CUS-9101",
            conn_factory=self._conn_factory,
            transport=fake_qev,
            mx_resolver=lambda _e: ("ok", 1),
        )
        self.assertEqual(res_pq["verified"], 1)
        self.assertEqual(res_pq["verified_contacts"][0]["email"], "d.mueller@pcw.gmbh")

        # 4. Now V3 selects Daniel Müller's verified personal email instead of info@!
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a_after = PF.assessment(self.conn, "CUS-9101")
        self.assertTrue(a_after["ready"])
        self.assertEqual(a_after["state"], "related_route_ready")
        sel = self.conn.execute("SELECT name, email FROM contacts WHERE id=?", (a_after["selected_contact_id"],)).fetchone()
        self.assertEqual(sel["email"], "d.mueller@pcw.gmbh")
        self.assertEqual(sel["name"], "Daniel Müller")

    def test_e2e_no_hints_releases_info_only_after_domain_b2b_exhausted(self):
        self._seed_prospect_customer(
            cid="CUS-9102",
            pid="PRO-9102",
            name="ASEP Industries",
            domain="asepindustries.com.my",
            country="马来西亚",
            info_email="info@asepindustries.com.my",
            info_accept_all=0,
            hints=[],
        )
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a_before = PF.assessment(self.conn, "CUS-9102")
        self.assertFalse(a_before["ready"])
        self.assertEqual(a_before["state"], "enrichment_pending")

        res_b2b = B2B.run_batch(
            limit=3,
            customer_id="CUS-9102",
            conn_factory=self._conn_factory,
            hunter_domain_transport=lambda d, k: {"data": {"pattern": None, "accept_all": False, "emails": []}},
            qev_transport=lambda e, _k=None: {"email": e, "result": "invalid", "accept_all": False, "disposable": False, "safe_to_send": False, "success": "true"},
            mx_resolver=lambda _e: ("ok", 1),
        )
        self.assertTrue(res_b2b["ok"])

        # After domain B2B finds nothing and there are no named hints, info@ is cleanly released!
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a_after = PF.assessment(self.conn, "CUS-9102")
        self.assertTrue(a_after["ready"])
        self.assertEqual(a_after["state"], "referral_ready")

    def test_unverified_hint_never_materializes_and_catchall_does_not_stall(self):
        self._seed_prospect_customer(
            cid="CUS-9103",
            pid="PRO-9103",
            name="TechnoCompound",
            domain="technocompound.com",
            country="德国",
            info_email="info@technocompound.com",
            info_accept_all=1,
            hints=[
                {
                    "name": "Markus Dös",
                    "reported_role": "Leiter Einkauf & Materialwirtschaft",
                    "source_url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/FAKE",
                    "source_opened": False,
                    "model_excerpt_for_followup": "Markus Dös – Head of Purchasing",
                }
            ],
        )
        # Domain B2B runs first, then because domain is accept_all=1, Pattern+QEV is skipped
        # and Markus Dös is NEVER inserted with an unverified email.
        B2B.run_batch(
            limit=3,
            customer_id="CUS-9103",
            conn_factory=self._conn_factory,
            hunter_domain_transport=lambda d, k: {"data": {"pattern": "{first}.{last}", "accept_all": True, "emails": []}},
            qev_transport=lambda e, _k=None: {"email": e, "result": "valid", "accept_all": True, "disposable": False, "safe_to_send": False, "success": "true"},
            mx_resolver=lambda _e: ("ok", 1),
        )
        cnt = self.conn.execute("SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-9103'").fetchone()[0]
        self.assertEqual(cnt, 1)  # Only original info@, never unverified personal email!
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a = PF.assessment(self.conn, "CUS-9103")
        self.assertTrue(a["ready"])
        self.assertEqual(a["state"], "referral_ready")

    def test_hunter_429_quota_cooldown_prevents_enrichment_stall(self):
        import urllib.error
        self._seed_prospect_customer(
            cid="CUS-9104",
            pid="PRO-9104",
            name="ASEP Test",
            domain="aseptest.example",
            country="马来西亚",
            info_email="info@aseptest.example",
            info_accept_all=0,
            hints=[],
        )
        def raise_429(domain, key):
            raise urllib.error.HTTPError("https://api.hunter.io", 429, "Too Many Requests", {}, None)

        res = B2B.run_batch(
            limit=2,
            customer_id="CUS-9104",
            conn_factory=self._conn_factory,
            hunter_domain_transport=raise_429,
            qev_transport=lambda e, _k=None: {"email": e, "result": "invalid", "accept_all": False, "disposable": False, "safe_to_send": False, "success": "true"},
            mx_resolver=lambda _e: ("ok", 1),
        )
        self.assertIn("hunter", res["halted_providers"])
        self.assertTrue(B2B.provider_in_quota_cooldown(self.conn, "hunter"))
        # Because Hunter is in 429 quota cooldown and there are no named hints,
        # V3 must NOT stall in enrichment_pending; it releases referral_ready cleanly.
        with patch.object(B2B, "configured_providers", return_value=["hunter"]), patch.object(QEV, "configured", return_value=True):
            a = PF.assessment(self.conn, "CUS-9104")
        self.assertTrue(a["ready"])
        self.assertEqual(a["state"], "referral_ready")

    def test_google_decision_rescues_multilingual_rejects_noise_and_ranks_top2(self):
        import gemini_decision_engine as GDEC
        self._seed_prospect_customer(
            cid="CUS-9105",
            pid="PRO-9105",
            name="Balkan Polymer",
            domain="balkanpoly.com",
            country="德国",
            info_email="info@balkanpoly.com",
            info_accept_all=0,
            hints=[
                {
                    "name": "Mehmet Kaya",
                    "reported_role": "Fabrika Müdürü",  # Turkish plant manager (not in static regex)
                    "source_url": "https://balkanpoly.com/team",
                    "source_opened": True,
                    "model_excerpt_for_followup": "Mehmet Kaya - Fabrika Müdürü (Plant Manager)",
                },
                {
                    "name": "Anna Novak",
                    "reported_role": "Geschäftsführer",  # Heuristic MD, lower buyer prob
                    "source_url": "https://balkanpoly.com/impressum",
                    "source_opened": True,
                    "model_excerpt_for_followup": "Anna Novak - Geschäftsführer",
                },
                {
                    "name": "Peter Weber",
                    "reported_role": "Geschäftsführer",  # Heuristic MD, higher buyer prob
                    "source_url": "https://balkanpoly.com/impressum",
                    "source_opened": True,
                    "model_excerpt_for_followup": "Peter Weber - Geschäftsführer (Operations & Sourcing)",
                },
                {
                    "name": "Lukas Bauer",
                    "reported_role": "Datenschutzbeauftragter",  # Disguised DPO -> must reject
                    "source_url": "https://balkanpoly.com/impressum",
                    "source_opened": True,
                    "model_excerpt_for_followup": "Lukas Bauer - Datenschutzbeauftragter",
                },
            ],
        )

        def fake_classify(name, title, page_url="", snippet=""):
            if "Mehmet" in name:
                return {
                    "role_bucket": "procurement_buyer",
                    "role_bucket_confidence": 0.88,
                    "is_decision_maker_or_buyer_prob": 0.91,
                    "reject_as_privacy_or_irrelevant": False,
                }
            if "Peter" in name:
                return {
                    "role_bucket": "owner_ceo_md",
                    "role_bucket_confidence": 0.92,
                    "is_decision_maker_or_buyer_prob": 0.85,
                    "reject_as_privacy_or_irrelevant": False,
                }
            if "Anna" in name:
                return {
                    "role_bucket": "owner_ceo_md",
                    "role_bucket_confidence": 0.90,
                    "is_decision_maker_or_buyer_prob": 0.62,
                    "reject_as_privacy_or_irrelevant": False,
                }
            return {
                "role_bucket": "privacy_dpo_legal",
                "role_bucket_confidence": 0.96,
                "is_decision_maker_or_buyer_prob": 0.02,
                "reject_as_privacy_or_irrelevant": True,
            }

        with patch.object(GDEC, "available", return_value=True), patch.object(GDEC, "classify_contact_role", side_effect=fake_classify):
            plan = PQ.find_eligible_candidates(self.conn, customer_id="CUS-9105", limit=10)
        # Top-2 cap enforced, DPO rejected, Turkish plant manager rescued as #1, Peter Weber ranked #2 above Anna!
        self.assertEqual([p["contact_name"] for p in plan], ["Mehmet Kaya", "Peter Weber"])
        # Germany uses f.last first and <=3 candidates per person!
        self.assertEqual(plan[0]["candidates"][0]["template"], "f.last")
        self.assertLessEqual(len(plan[0]["candidates"]), 3)

    def test_country_template_priority_and_qev_anti_ban_guardrails(self):
        # 1. Country templates
        self.assertEqual(PQ.country_zero_peer_templates("德国", role_rank=3), ("f.last", "first.last", "flast"))
        self.assertEqual(PQ.country_zero_peer_templates("意大利", role_rank=3), ("first.last", "f.last", "first"))
        self.assertEqual(PQ.country_zero_peer_templates("马来西亚", role_rank=0), ("first.last", "first", "f.last"))

        # 2. Per-domain 30d cap blocks probing once 6 non-generic probes exist on domain
        self._seed_prospect_customer(
            cid="CUS-9106",
            pid="PRO-9106",
            name="Cap Test SRL",
            domain="captest.it",
            country="意大利",
            info_email="info@captest.it",
            info_accept_all=0,
            hints=[{"name": "Mario Rossi", "reported_role": "Presidente", "source_url": "https://captest.it/", "source_opened": True}],
        )
        ts = db.now_str()
        for i in range(6):
            self.conn.execute(
                "INSERT INTO crm_qev_verifications (email, status, verdict, accept_all, disposable, safe_to_send, updated_at) VALUES (?, 'completed', 'invalid', 0, 0, 0, ?)",
                (f"user{i}@captest.it", ts),
            )
        self.conn.commit()
        self.assertEqual(PQ.find_eligible_candidates(self.conn, customer_id="CUS-9106"), [])

        # 3. Daily invalid-streak circuit breaker halts zero-peer probes cleanly
        self._seed_prospect_customer(
            cid="CUS-9107",
            pid="PRO-9107",
            name="Breaker Test SRL",
            domain="breakertest.it",
            country="意大利",
            info_email="info@breakertest.it",
            info_accept_all=0,
            hints=[{"name": "Luigi Verdi", "reported_role": "Presidente", "source_url": "https://breakertest.it/", "source_opened": True}],
        )
        for i in range(3):
            HINTS.record_attempt(
                self.conn, f"CUS-OLD{i}", f"old{i}.de", "pattern_qev", f"u{i}:v{i}", "no_match",
                provider="zero_peer_common", meta={"tried": 3}, stamp=ts,
            )
        self.conn.commit()
        calls = []
        res = PQ.run_batch(
            limit=5,
            customer_id="CUS-9107",
            conn_factory=self._conn_factory,
            transport=lambda e, _k=None: calls.append(e) or {"email": e, "result": "invalid", "accept_all": False, "disposable": False, "safe_to_send": False, "success": "true"},
            mx_resolver=lambda _e: ("ok", 1),
        )
        self.assertEqual(calls, [])
        self.assertTrue(res["zero_peer_breaker_tripped"])
        self.assertTrue(any("invalid_streak_breaker" in s for s in res["skipped_anti_ban"]))

    def test_www_fallback_geodns_doh_union_and_headless_chrome_safety(self):
        import ssl
        import local_chrome_cdp as CDP
        import prospect_source_identity_resolver as PSIR

        # 1. Apex -> www. fallback on SSLCertVerificationError
        seen_hosts = []
        class FakeResp:
            status = 200
            def getheader(self, k, d=None):
                return "text/html; charset=utf-8" if k.lower() == "content-type" else d
            def read(self, n=-1):
                return b"<html><body>Nevicolor Compounds & Masterbatch</body></html>"

        class FakeConn:
            def __init__(self, h, ip):
                self.h = h
                seen_hosts.append(h)
            def request(self, *a, **kw):
                if self.h == "nevicolor.it":
                    raise ssl.SSLCertVerificationError("hostname mismatch")
            def getresponse(self):
                return FakeResp()
            def close(self):
                pass

        html = SBT.fetch(
            "https://nevicolor.it/",
            resolver=lambda h: ("93.184.216.34",),
            connection=FakeConn,
        )
        self.assertIn("Nevicolor", html)
        self.assertEqual(seen_hosts, ["nevicolor.it", "www.nevicolor.it"])

        # 2. GeoDNS DoH union returns global IPs when allow_geodns_union=True,
        # preserves strict intersection when False, and ALWAYS blocks private IPs.
        class FakeDoHResp:
            def __init__(self, data):
                self._data = data
            def raise_for_status(self):
                pass
            def json(self):
                return self._data

        class FakeHttpxClient:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                pass
            def get(self, endpoint, params=None, headers=None):
                ip = "104.18.10.1" if "dns.google" in endpoint else "104.18.20.2"
                return FakeDoHResp({"Status": 0, "Question": [{"name": "www.xing.com."}], "Answer": [{"type": 1, "data": ip}]})

        with patch("httpx.Client", FakeHttpxClient):
            with self.assertRaises(ValueError):
                PSIR._double_doh_card_public_ips("www.xing.com", allow_geodns_union=False)
            ips = PSIR._double_doh_card_public_ips("www.xing.com", allow_geodns_union=True)
            self.assertEqual(ips, ["104.18.10.1", "104.18.20.2"])

        # 3. Headless Chrome helper skips login-walled social hosts & PDFs, and fails closed on CAPTCHA.
        self.assertIsNone(CDP.headless_fetch_html("https://www.linkedin.com/in/someone/"))
        self.assertIsNone(CDP.headless_fetch_html("https://example.com/catalog.pdf"))

    def test_tomba_domain_and_person_finder_e2e(self):
        self._seed_prospect_customer(
            cid="CUS-9108",
            pid="PRO-9108",
            name="Tomba Poly GmbH",
            domain="tombapoly.de",
            country="德国",
            info_email="info@tombapoly.de",
            info_accept_all=0,
            hints=[
                {
                    "name": "Stefan Klein",
                    "reported_role": "Leiter Einkauf",
                    "source_url": "https://tombapoly.de/impressum",
                    "source_opened": True,
                }
            ],
        )

        def fake_tomba_domain(dom, key, secret):
            return {
                "data": {
                    "pattern": "{f}.{last}",
                    "catch_all": False,
                    "emails": [
                        {
                            "email": "s.klein@tombapoly.de",
                            "first_name": "Stefan",
                            "last_name": "Klein",
                            "position": "Leiter Einkauf",
                            "score": 95,
                            "verification": {"status": True},
                            "sources": [{"uri": "https://tombapoly.de/kontakt"}],
                        }
                    ],
                }
            }

        def fake_qev(email, _k=None):
            ok = (email == "s.klein@tombapoly.de")
            return {
                "email": email,
                "result": "valid" if ok else "invalid",
                "reason": "accepted_email" if ok else "rejected_email",
                "accept_all": False,
                "disposable": False,
                "safe_to_send": ok,
                "success": "true",
            }

        res = B2B.run_batch(
            limit=3,
            customer_id="CUS-9108",
            conn_factory=self._conn_factory,
            tomba_domain_transport=fake_tomba_domain,
            tomba_transport=lambda f, l, d, k, s: {"data": {}},
            qev_transport=fake_qev,
            mx_resolver=lambda _e: ("ok", 1),
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["verified"], 1)
        self.assertEqual(res["verified_contacts"][0]["email"], "s.klein@tombapoly.de")
        self.assertEqual(res["domain_searches"][0]["provider"], "tomba_domain_search")
        # V3 now routes directly to Stefan Klein (buyer_route_ready)!
        a = PF.assessment(self.conn, "CUS-9108")
        self.assertTrue(a["ready"])
        self.assertEqual(a["state"], "buyer_route_ready")

    def test_domain_search_official_page_sales_manager_skips_qev_credit(self):
        self._seed_prospect_customer(
            cid="CUS-9109",
            pid="PRO-9109",
            name="Sales Trap Sdn Bhd",
            domain="salestrap.com.my",
            country="马来西亚",
            info_email="info@salestrap.com.my",
            info_accept_all=0,
            hints=[],
        )
        qev_calls = []

        def fake_tomba_domain(dom, key, secret):
            return {
                "data": {
                    "pattern": "{first}",
                    "catch_all": False,
                    "emails": [
                        {
                            "email": "roy@salestrap.com.my",
                            "first_name": "Roy",
                            "last_name": "Yap",
                            "position": "Founder",  # Mislabeled by B2B DB!
                            "score": 99,
                            "verification": {"status": True},
                            "sources": [{"uri": "https://www.salestrap.com.my/roy-yap"}],
                        }
                    ],
                }
            }

        def fake_official_page(url):
            return "<html><body><h1>Roy Yap, Sales Manager</h1><p>Email: roy@salestrap.com.my</p></body></html>"

        res = B2B.run_batch(
            limit=3,
            customer_id="CUS-9109",
            conn_factory=self._conn_factory,
            tomba_domain_transport=fake_tomba_domain,
            tomba_transport=lambda f, l, d, k, s: {"data": {}},
            qev_transport=lambda e, _k=None: qev_calls.append(e) or {"email": e, "result": "valid", "accept_all": False, "disposable": False, "safe_to_send": True, "success": "true"},
            mx_resolver=lambda _e: ("ok", 1),
            source_fetcher=fake_official_page,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["verified"], 0)
        # Crucial: ZERO QEV credits spent because official page confirmed Sales Manager!
        self.assertEqual(qev_calls, [])


if __name__ == "__main__":
    unittest.main()
