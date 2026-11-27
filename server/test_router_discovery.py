import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

import db
import router_discovery as R


class ProspectDiscoveryRouterTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="prospect-router-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_path = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _seed_candidate(self, cid="PRO-R1", status="qualified", discovery_run_id=None):
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO prospect_candidates
                   (id,discovery_run_id,company_name,normalized_name,country,website,domain,company_type,buyer_fit,
                    review_priority,review_tier,email,discovery_status,total_score,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, discovery_run_id, "Router Additives", "router additives", "UAE", "https://router.example/",
                 "router.example", "distributor", "distributor_buyer", 75, "high",
                 "sales@router.example", status, 70, now, now),
            )
            conn.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,confidence,created_at)
                   VALUES(?,?,?, 'website_page', ?,?,?,?,?)""",
                ("PEV-" + cid, cid, "HALS-944", "https://router.example/products",
                 "Products", "HALS 944", 0.9, now),
            )
            conn.execute(
                """INSERT INTO prospect_product_matches
                   (id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                ("PMT-" + cid, cid, "HALS-944", "strong", 40, "HALS 944", 1, now, now),
            )
            conn.commit()
        finally:
            conn.close()

    def test_direct_prospect_link_reaches_item_beyond_default_200(self):
        self._seed_candidate("PRO-LATE", status="discovered")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.executemany(
                """INSERT INTO prospect_candidates
                   (id,company_name,normalized_name,country,discovery_status,
                    review_priority,total_score,created_at,updated_at)
                   VALUES(?,?,?,'Italy','discovered',95,95,?,?)""",
                [(f"PRO-HIGH-{i:03d}",f"Synthetic Buyer {i}",f"synthetic buyer {i}",now,now)
                 for i in range(205)],
            )
            conn.commit()
            self.assertGreaterEqual(conn.execute(
                "SELECT COUNT(*) FROM prospect_candidates WHERE review_priority>75"
            ).fetchone()[0],200)
        finally:
            conn.close()
        direct=R.list_prospects(ids="PRO-LATE",compact=1,limit=1)
        self.assertEqual([x["id"] for x in direct["items"]],["PRO-LATE"])
        self.assertIn("contact_summary",direct["items"][0])
        self.assertIn("matches",direct["items"][0])
        self.assertIn("evidence_profile",direct["items"][0])

    def test_prospect_ui_jump_uses_single_target_id_not_paginated_list(self):
        source=(Path(__file__).resolve().parent.parent/"web/app.js").read_text()
        self.assertIn("await renderProspects({focusId:id})",source)
        self.assertIn("await renderProspects({focusId:prospectId})",source)
        self.assertIn('"/api/prospects?compact=1&limit=1&ids="+encodeURIComponent(targetId)',source)
        self.assertIn("if(targetId)items=selected;",source)
        self.assertIn('"/category-promotion-preflight"',source)
        self.assertIn("data-prospect-return-all",source)

    def test_official_contact_research_refreshes_grade_evidence_without_outreach(self):
        self._seed_candidate(cid="PRO-EVIDENCE",status="discovered")
        website="https://router.example/products/ao-1010"
        evidence={
            "website":"https://router.example/","contact_research_status":"no_contact_found",
            "pages":[{"url":website,"page_type":"products",
                      "text":"Official AO-1010 polymer additive products","links":[]}],
            "matches":[{"product_code":"AO-1010","match_type":"strong",
                        "match_score":40,"reason":"Antioxidant 1010 published grade",
                        "evidence_count":1,
                        "evidence":[{"source_url":website,"page_type":"products",
                                     "matched_terms":["AO-1010"],
                                     "match_type":"strong"}]}],
            "combined_text":"Antioxidant 1010 polymer additive distribution",
            "company_type":"distributor",
            "contacts":[],"phones":[],"emails":[],"errors":[],
        }
        with mock.patch.object(R.PWR,"research_website",return_value=evidence):
            result=R.research_prospect_contacts("PRO-EVIDENCE")
        self.assertTrue(result["ok"])
        self.assertEqual(result["official_match_refresh"]["created_or_upgraded_matches"],1)
        conn=db.get_conn()
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM prospect_product_matches WHERE candidate_id=? AND product_code=?",
                ("PRO-EVIDENCE","AO-1010"),
            ).fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        finally:
            conn.close()

    def test_products_runs_and_prospect_reads(self):
        products = R.list_products()["items"]
        product_codes = {x["product_code"] for x in products}
        self.assertEqual(len(product_codes), 20)
        self.assertTrue({"AO-1010","AO-1076","UV-531","HALS-770","DBDPE","BDP"}.issubset(product_codes))
        conn = db.get_conn()
        try:
            run = R.RUN.create_run(conn, product_codes=["AO-1010"], country="India")
        finally:
            conn.close()
        self.assertEqual(R.get_run(run["id"])["status"], "pending")
        self.assertEqual(R.get_run(run["id"])["intent_stats"], {})
        self.assertEqual(R.get_run(run["id"])["funnel_stats"], {})
        self.assertEqual(R.get_run(run["id"])["progress"], {"candidate_limit": 20})
        self._seed_candidate("PRO-COUNTRY", "qualified")
        item = R.get_prospect("PRO-COUNTRY")
        self.assertIn("country_validation_signals", item)
        self.assertNotIn("country_validation_signals_json", item)
        self.assertTrue(any(x["id"] == run["id"] for x in R.list_runs()["items"]))

    def test_compact_discovery_reads_keep_business_state_but_drop_heavy_fields(self):
        self._seed_candidate("PRO-COMPACT", "qualified")
        products = R.list_products(compact=1)["items"]
        self.assertTrue(products)
        self.assertEqual(set(products[0]).issubset({"product_code", "category", "display_label"}), True)

        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,created_at)
                   VALUES(?,?,'exhibition_directory',?,?,?,?,?)""",
                (
                    "PEV-SOURCE-PRO-COMPACT", "PRO-COMPACT",
                    "https://expo.example/exhibitors", "Website",
                    json.dumps({
                        "provider":"web_search",
                        "provider_id":"exhibition_directory",
                        "source_id":"SRC-VN-EXPO-WIRECABLE",
                        "source_name":"Vietnam Wire & Cable Show",
                        "source_company_name":"Router Additives",
                        "source_country_clue":"Vietnam",
                        "source_context_text":"PVC compound for electric cable applications",
                        "source_prefilter":{"reason_code":"product_signal_pass","decision":"pass"},
                    }),
                    0.55, now,
                ),
            )
            conn.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,created_at)
                   VALUES(?,?,'candidate_signal',?,?,?,?,?)""",
                (
                    "PEV-ICP-PRO-COMPACT", "PRO-COMPACT",
                    "https://expo.example/exhibitors", "Audited Source Buyer ICP",
                    "Buyer ICP 保留：明确为下游聚合物加工；具体牌号需求仍待验证",
                    0.60, now,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        summary = R.list_prospects(ids="PRO-COMPACT", summary_only=1, limit=5)["items"][0]
        self.assertEqual(summary["id"], "PRO-COMPACT")
        self.assertIn("v2_score", summary)
        self.assertIn("contact_summary", summary)
        self.assertIn("review_due", summary)
        self.assertEqual(summary["source_summary"]["source_id"], "SRC-VN-EXPO-WIRECABLE")
        self.assertEqual(summary["source_summary"]["source_name"], "Vietnam Wire & Cable Show")
        self.assertTrue(summary["buyer_icp_signal"]["retained"])
        self.assertEqual(summary["product_match_count"], 1)
        self.assertNotIn("evidence_details", summary)

        compact = R.list_prospects(ids="PRO-COMPACT", compact=1, limit=5)["items"][0]
        self.assertEqual(compact["id"], "PRO-COMPACT")
        self.assertIn("matches", compact)
        self.assertIn("v2_score", compact)
        self.assertNotIn("description", compact)
        self.assertNotIn("country_validation_signals", compact)
        self.assertLessEqual(len(compact.get("matches") or []), 5)
        self.assertEqual(compact["source_summary"]["source_key"], "SRC-VN-EXPO-WIRECABLE")
        self.assertEqual(compact["source_summary"]["source_country_clue"], "Vietnam")
        self.assertEqual(compact["source_summary"]["prefilter"]["reason_code"], "product_signal_pass")
        self.assertTrue(compact["buyer_icp_signal"]["retained"])

    def test_discovery_achievements_keep_promoted_candidates_visible(self):
        conn = db.get_conn()
        try:
            run = R.RUN.create_run(conn, product_codes=["HALS-944"], country="UAE")
        finally:
            conn.close()
        self._seed_candidate("PRO-ACH-HIGH", "qualified", run["id"])
        self._seed_candidate("PRO-ACH-CRM", "promoted_to_crm", run["id"])
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                "INSERT INTO customers(id,name,status,priority,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                ("CUS-ACH-1", "Promoted Discovery Customer", "待背调", "A", now, now),
            )
            conn.execute(
                "UPDATE prospect_candidates SET crm_customer_id='CUS-ACH-1' WHERE id='PRO-ACH-CRM'"
            )
            conn.commit()
        finally:
            conn.close()

        current = R.discovery_achievements(run_id=run["id"], view="all")
        ids = {x["id"] for x in current["items"]}
        self.assertEqual(ids, {"PRO-ACH-HIGH", "PRO-ACH-CRM"})
        self.assertEqual(current["counts"]["all"], 2)
        self.assertEqual(current["counts"]["high"], 2)
        self.assertEqual(current["counts"]["promoted"], 1)
        promoted = next(x for x in current["items"] if x["id"] == "PRO-ACH-CRM")
        self.assertEqual(promoted["crm_customer_id"], "CUS-ACH-1")
        self.assertEqual(promoted["achievement_bucket"], "promoted")
        self.assertEqual(promoted["matches"][0]["product_code"], "HALS-944")

        history = R.discovery_achievements(view="promoted")
        self.assertTrue(any(x["id"] == "PRO-ACH-CRM" for x in history["items"]))

        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        index = (Path(__file__).parent.parent / "web" / "index.html").read_text()
        self.assertIn("/api/discovery/achievements", web)
        self.assertIn("Discovery 筛选结果", index)
        self.assertIn("Discovery 成果", index)
        self.assertIn("discovery-result-open-crm", web)
        self.assertIn("data-discovery-results-mode", index)
        self.assertIn("/app.js?v=", index)
        self.assertRegex(index, r'/styles\.css\?v=\d+')


    def test_category_opportunity_is_separate_from_specific_product_matches(self):
        self._seed_candidate("PRO-CAT", "discovered")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO prospect_evidence(
                     id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,
                     confidence,metadata_json,provenance,observed_at,created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "PEV-CAT", "PRO-CAT", None, "category_opportunity",
                    "https://router.example/", "Flame Retardant",
                    "类别机会待复核：工程塑料场景支持阻燃剂类别研究，但没有具体牌号证据。",
                    0.55,
                    json.dumps({
                        "category": "Flame Retardant",
                        "opportunity_type": "category_only",
                        "opportunity_score": 10,
                        "source_product_code": "BDP",
                    }),
                    "test", now, now,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        detail = R.get_prospect("PRO-CAT")
        self.assertEqual([m["product_code"] for m in detail["matches"]], ["HALS-944"])
        self.assertEqual(detail["category_opportunities"][0]["category"], "Flame Retardant")

        listed = R.list_prospects(q="Router Additives")["items"]
        cat = next(x for x in listed if x["id"] == "PRO-CAT")
        self.assertEqual(cat["category_opportunities"][0]["category"], "Flame Retardant")

        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text()
        index = (Path(__file__).parent.parent / "web" / "index.html").read_text()
        self.assertIn("category_opportunities", web)
        self.assertIn("类别机会 ·", web)
        self.assertIn("暂无已确认具体产品匹配", web)
        self.assertIn("产品 / 应用 / 采购证据", web)
        self.assertIn("buyer_evidence", web)
        self.assertIn("为什么值得保留", web)
        self.assertIn("当前缺口", web)
        self.assertIn('id="prospectSourceFilter"', index)
        self.assertIn("买家明确 · 待产品证据", index)
        self.assertIn("/app.js?v=", index)

    def test_contact_research_refreshes_mixed_buyer_fit_from_official_site(self):
        self._seed_candidate("PRO-DEEP", "discovered")
        conn = db.get_conn()
        try:
            conn.execute(
                """UPDATE prospect_candidates
                   SET target_country='UAE',country_validation_status='likely',
                       buyer_fit='mixed_peer_buyer',buyer_fit_reason='old mixed evidence',
                       contact_research_attempts=0
                   WHERE id='PRO-DEEP'"""
            )
            conn.commit()
        finally:
            conn.close()

        old_research = R.PWR.research_website
        old_wa = R.PWL.queue_researched_contacts
        R.PWR.research_website = lambda website, products: {
            "website": website,
            "pages": [{
                "url": website,
                "page_type": "homepage",
                "text": "UAE company. We manufacture masterbatch and polymer compounds for plastics.",
                "links": [],
                "html": "",
            }],
            "errors": [],
            "company_type": "masterbatch",
            "company_type_evidence": {"source_url": website, "page_type": "homepage"},
            "emails": [],
            "email_evidence": [],
            "phones": ["+971 50 123 4567"],
            "phone_evidence": [],
            "linkedin_url": None,
            "linkedin_source_url": None,
            "product_keywords": [],
            "application_keywords": ["masterbatch"],
            "matches": [{
                "product_code": "HALS-944",
                "match_type": "medium",
                "match_score": 15,
                "reason": "masterbatch application",
                "evidence_count": 1,
                "evidence": [],
            }],
            "contacts": [],
            "contact_research_status": "no_contact_found",
            "combined_text": "UAE company. We manufacture masterbatch and polymer compounds for plastics.",
        }
        def fail_if_bulk_wa_lookup(*args, **kwargs):
            raise AssertionError("contact research must not automatically queue WhatsApp lookups")
        R.PWL.queue_researched_contacts = fail_if_bulk_wa_lookup
        try:
            out = R.research_prospect_contacts("PRO-DEEP")
        finally:
            R.PWR.research_website = old_research
            R.PWL.queue_researched_contacts = old_wa

        self.assertEqual(out["wa_lookup"]["mode"], "targeted_only")
        self.assertEqual(out["wa_lookup"]["queued"], 0)
        self.assertEqual(out["buyer_fit_refresh"]["from"], "mixed_peer_buyer")
        self.assertEqual(out["buyer_fit_refresh"]["to"], "target_buyer")
        self.assertEqual(out["country_refresh"]["status"], "confirmed")
        conn = db.get_conn()
        try:
            row = conn.execute(
                """SELECT buyer_fit,country_validation_status,contact_research_attempts
                   FROM prospect_candidates WHERE id='PRO-DEEP'"""
            ).fetchone()
            self.assertEqual(row["buyer_fit"], "target_buyer")
            self.assertEqual(row["country_validation_status"], "confirmed")
            self.assertEqual(row["contact_research_attempts"], 1)
        finally:
            conn.close()

    def test_discovery_countries_api_is_grouped_and_complete(self):
        d = R.list_discovery_countries()
        self.assertEqual(len(d["items"]), len(R.PDS.MVP_ACTIVE_COUNTRIES))
        self.assertEqual(len(d["groups"]), len(R.PDS.COUNTRY_REGIONS))
        countries = {x["country"] for x in d["items"]}
        self.assertIn("India", countries)
        self.assertIn("Saudi Arabia", countries)
        self.assertIn("South Korea", countries)
        self.assertIn("Brazil", countries)
        self.assertTrue({"Italy", "Germany", "United States"}.issubset(countries))
        self.assertTrue({"Iran", "Russia"}.isdisjoint(countries))

    def test_discovery_products_include_catalog_display_labels(self):
        conn=db.get_conn()
        try:
            conn.execute("INSERT OR REPLACE INTO products(code,name,category,aliases,source) VALUES(?,?,?,?,?)",("BP-12","BP-12（UV-531）","紫外线吸收剂","UV-531","PRODUCT LIST-LUOKE CHEM.pdf"))
            conn.commit()
        finally:
            conn.close()
        items=R.list_products()["items"]
        uv=next(x for x in items if x["product_code"]=="UV-531")
        self.assertEqual(uv["display_label"],"BP-12 / UV-531")
        self.assertEqual(uv["catalog_code"],"BP-12")

    def test_list_prospects_filters_by_buyer_fit_and_priority(self):
        self._seed_candidate("PRO-HIGH", "discovered")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO prospect_candidates
                   (id,company_name,normalized_name,country,website,domain,company_type,buyer_fit,
                    review_priority,review_tier,discovery_status,total_score,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("PRO-PEER", "Peer Additives", "peer additives", "UAE", "https://peer.example/",
                 "peer.example", "manufacturer", "supplier_peer", 0, "low", "discovered", 80, now, now),
            )
            conn.commit()
        finally:
            conn.close()
        self._seed_candidate("PRO-REJECTED", "rejected")
        self._seed_candidate("PRO-MISMATCH", "discovered")
        conn = db.get_conn()
        try:
            conn.execute(
                "UPDATE prospect_candidates SET country_validation_status='mismatch',review_priority=80 WHERE id='PRO-MISMATCH'"
            )
            conn.commit()
        finally:
            conn.close()
        reviewable = R.list_prospects(min_priority=45, reviewable_only=True)["items"]
        self.assertEqual([x["id"] for x in reviewable], ["PRO-HIGH"])
        peers = R.list_prospects(buyer_fit="supplier_peer")["items"]
        self.assertEqual([x["id"] for x in peers], ["PRO-PEER"])

    def test_run_summary_and_prospect_run_filter(self):
        conn = db.get_conn()
        try:
            run = R.RUN.create_run(conn, product_codes=["AO-1010"], country="India")
            conn.execute(
                "UPDATE discovery_runs SET new_candidates=1,qualified_candidates=1,funnel_stats_json=? WHERE id=?",
                ('{"candidate_created":1,"qualified_created":1,"noncommercial_result":3,"country_mismatch":1,"existing_prospect_proactive_scanned":5,"existing_prospect_proactive_rejected":2}', run["id"]),
            )
            conn.commit()
        finally:
            conn.close()
        self._seed_candidate("PRO-RUN", "qualified", run["id"])
        self._seed_candidate("PRO-OLD", "qualified", None)
        only_run = R.list_prospects(discovery_run_id=run["id"])["items"]
        self.assertEqual([x["id"] for x in only_run], ["PRO-RUN"])
        summary = R.get_run(run["id"])["summary"]
        self.assertEqual(summary["new_candidates"], 1)
        self.assertEqual(summary["qualified_created"], 1)
        self.assertEqual(summary["filtered_count"], 6)
        self.assertEqual(summary["existing_prospect_proactive_scanned"], 5)
        self.assertEqual(summary["existing_prospect_proactive_rejected"], 2)
        self.assertEqual(summary["rejection_breakdown"]["existing_prospect_proactive_rejected"], 2)
        self.assertEqual(summary["candidate_status_counts"], {"qualified": 1})

    def test_manual_evidence_hold_and_promote(self):
        self._seed_candidate()
        result = R.add_manual_evidence(
            "PRO-R1",
            R.ManualEvidenceIn(
                evidence_type="linkedin_profile",
                source_url="https://www.linkedin.com/company/router-additives",
                raw_text="manual verification",
            ),
        )
        self.assertTrue(result["evidence_id"])
        self.assertEqual(R.hold("PRO-R1")["status"], "on_hold")
        with self.assertRaises(HTTPException):
            R.promote("PRO-R1")
        conn = db.get_conn()
        try:
            conn.execute("UPDATE prospect_candidates SET discovery_status='qualified' WHERE id='PRO-R1'")
            conn.commit()
        finally:
            conn.close()
        guard = R.get_promotion_guard("PRO-R1")
        self.assertEqual(guard["buyer_fit"], "distributor_buyer")
        promoted = R.promote("PRO-R1", R.PromoteIn())
        self.assertTrue(promoted["created"])
        conn = db.get_conn()
        try:
            p = conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-R1'").fetchone()
            self.assertEqual(p["discovery_status"], "promoted_to_crm")
            self.assertEqual(p["linkedin_url"], "https://www.linkedin.com/company/router-additives")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE customer_id=?", (p["crm_customer_id"],)
            ).fetchone()[0], 0)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM whatsapp_outbox WHERE customer_id=?", (p["crm_customer_id"],)
            ).fetchone()[0], 0)
        finally:
            conn.close()

    def test_contact_api_crud_human_review_and_single_primary(self):
        self._seed_candidate("PRO-C")
        a=R.add_prospect_contact("PRO-C",R.ProspectContactIn(name="Alice",job_title="Procurement Manager",email="alice@router.example",source_type="manual"))["contact"]
        b=R.add_prospect_contact("PRO-C",R.ProspectContactIn(name="Bob",job_title="Export Sales",email="bob@router.example",source_type="manual"))["contact"]
        self.assertEqual(a["role_type"],"procurement"); self.assertEqual(b["role_type"],"sales_referral")
        self.assertEqual(len(R.list_prospect_contacts("PRO-C")["items"]),2)
        accepted=R.accept_prospect_contact("PRO-C",a["id"])["contact"]; self.assertEqual(accepted["verification_status"],"accepted")
        summary=next(x for x in R.list_prospects(limit=200)["items"] if x["id"]=="PRO-C")["contact_summary"]
        self.assertEqual(summary["accepted"],1)
        self.assertEqual(summary["accepted_relevant"],1)
        self.assertEqual(summary["primary_relevant"]["id"],a["id"])
        rejected=R.reject_prospect_contact("PRO-C",b["id"])["contact"]; self.assertEqual(rejected["verification_status"],"rejected")
        R.primary_prospect_contact("PRO-C",a["id"]); R.primary_prospect_contact("PRO-C",b["id"])
        items=R.list_prospect_contacts("PRO-C")["items"]; self.assertEqual(sum(x["is_primary"] for x in items),1); self.assertEqual(items[0]["id"],b["id"])
        patched=R.patch_prospect_contact("PRO-C",a["id"],R.ProspectContactPatch(job_title="Strategic Sourcing Manager"))["contact"]
        self.assertEqual(patched["role_type"],"procurement"); self.assertEqual(patched["verification_status"],"accepted")
        self.assertIn("role_signals",patched); self.assertIn("verification_signals",patched)

    def test_contact_api_guards_membership_and_generic_patch_cannot_accept(self):
        self._seed_candidate("PRO-C1"); self._seed_candidate("PRO-C2")
        c=R.add_prospect_contact("PRO-C1",R.ProspectContactIn(name="Alice"))["contact"]
        with self.assertRaises(HTTPException) as x: R.accept_prospect_contact("PRO-C2",c["id"])
        self.assertEqual(x.exception.status_code,404)
        with self.assertRaises(HTTPException) as y: R.patch_prospect_contact("PRO-C1",c["id"],R.ProspectContactPatch(verification_status="accepted"))
        self.assertEqual(y.exception.status_code,400)

    def test_defer_sets_review_date_and_relevant_accept_reactivates(self):
        self._seed_candidate("PRO-LIFE")
        c=R.add_prospect_contact(
            "PRO-LIFE",
            R.ProspectContactIn(
                name="Procurement Person",
                job_title="Procurement Manager",
                email="buyer@router.example",
                source_type="manual",
            ),
        )["contact"]
        deferred=R.defer_prospect(
            "PRO-LIFE",
            R.ProspectDeferIn(days=30,reason="本轮未找到合适采购/技术联系人"),
        )
        self.assertEqual(deferred["status"],"on_hold")
        self.assertTrue(deferred["next_contact_review_at"])
        detail=R.get_prospect("PRO-LIFE")
        self.assertFalse(detail["review_due"])
        self.assertEqual(detail["hold_reason"],"本轮未找到合适采购/技术联系人")

        conn=db.get_conn()
        try:
            conn.execute(
                "UPDATE prospect_candidates SET next_contact_review_at='2000-01-01 00:00:00' WHERE id='PRO-LIFE'"
            )
            conn.commit()
        finally:
            conn.close()
        self.assertTrue(R.get_prospect("PRO-LIFE")["review_due"])

        accepted=R.accept_prospect_contact("PRO-LIFE",c["id"])["contact"]
        self.assertEqual(accepted["verification_status"],"accepted")
        detail=R.get_prospect("PRO-LIFE")
        self.assertEqual(detail["discovery_status"],"qualified")
        self.assertIsNone(detail["next_contact_review_at"])
        self.assertIsNone(detail["hold_reason"])


    def test_contact_ui_static_contract(self):
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text()
        self.assertIn('prospect-contacts',web); self.assertIn('研究联系人',web); self.assertIn('data-contact-accept',web)
        self.assertIn("c.whatsapp?' · WhatsApp:",web)
        self.assertIn('prospect-defer-contact',web); self.assertIn('30天后复查',web)
        self.assertIn('可转介开发',web); self.assertIn('接受为转介入口',web); self.assertIn('gateway_found',web)
        self.assertIn('data-contact-wa-check',web); self.assertIn('check-whatsapp',web); self.assertIn('WA账号：查询中',web)
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text(); self.assertIn('/app.js?v=',index)

    def test_v2_score_api_and_ui_explanation_contract(self):
        self._seed_candidate("PRO-S")
        got=R.get_prospect_score("PRO-S")["score"]
        self.assertEqual(got["score_version"],"v2.1"); self.assertIn("contact_score",got)
        rec=R.recalculate_prospect_score("PRO-S")["score"]; self.assertEqual(rec["total_score"],got["total_score"])
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text()
        self.assertIn('V2 Score',web); self.assertIn('MVP 审核优先级',web); self.assertIn('人工 accepted 联系人',web); self.assertIn('deterministic / 只读',web)
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text(); self.assertIn('/app.js?v=',index)

    def test_hq03_profile_v3_shadow_and_ui_contract(self):
        self._seed_candidate("PRO-HQ03")
        conn=db.get_conn()
        try:
            conn.execute(
                """UPDATE prospect_candidates
                   SET website='https://hq03.example/',domain='hq03.example',
                       buyer_fit='target_buyer',country_validation_status='likely',
                       company_type='compounder',email='info@hq03.example'
                   WHERE id='PRO-HQ03'"""
            )
            now=db.now_str()
            app={
                "strength":"strong",
                "resins":["PVC"],
                "applications":["wire and cable","flame retardant"],
                "category_hypotheses":["UV Absorber","Flame Retardant"],
                "candidate_products":[
                    {"product_code":"UV-531","category":"UV Absorber","fit_score":5,
                     "matched_applications":["PVC"],"purchase_proof":False,
                     "reason":"application compatibility only"}
                ],
                "official_page_count":1,
                "official_excerpts":[{"source_url":"https://hq03.example/products","page_type":"products",
                                      "excerpt":"PVC compound for wire and cable"}],
            }
            purchase={
                "level":"P1","purchase_score":15,
                "strongest":{"level":"P1","purchase_score":15,
                             "reason":"official application implied need",
                             "source_url":"https://hq03.example/products",
                             "source_type":"official_website"},
                "items":[],"has_confirmed_trade_buyer":False,
                "search_snippets_are_weak_only":True,
            }
            R.HPE.persist_profile(conn,dict(conn.execute(
                "SELECT * FROM prospect_candidates WHERE id='PRO-HQ03'"
            ).fetchone()),app,purchase)
            score=R.HPE.persist_v3(conn,R.HPE.calculate_v3(conn,"PRO-HQ03"))
            conn.commit()
        finally:
            conn.close()

        profile=R.get_prospect_evidence_profile("PRO-HQ03")
        self.assertTrue(profile["shadow_only"])
        self.assertEqual(profile["profile"]["application"]["resins"],["PVC"])
        self.assertEqual(profile["profile"]["purchase"]["level"],"P1")
        self.assertEqual(profile["v3_score"]["score_version"],"quality-v3-shadow-hq03-v1")
        self.assertTrue(profile["v3_score"]["shadow_only"])

        summary=R.list_prospects(ids="PRO-HQ03",summary_only=1,limit=5)["items"][0]
        self.assertEqual(summary["evidence_profile"]["purchase"]["level"],"P1")
        self.assertEqual(summary["v3_quality_score"]["total_score"],score["total_score"])
        compact=R.list_prospects(ids="PRO-HQ03",compact=1,limit=5)["items"][0]
        self.assertEqual(compact["evidence_profile"]["candidate_products"][0]["product_code"],"UV-531")
        self.assertFalse(compact["evidence_profile"]["candidate_products"][0]["purchase_proof"])

        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text()
        self.assertIn('/research-evidence',web)
        self.assertIn('自动研究产品 / 应用 / 采购证据',web)
        self.assertIn('待核验，不代表客户采购',web)
        self.assertIn('Quality V3 Shadow',web)
        self.assertIn('不影响 V2/Promotion',web)

    def test_importyeti_manual_trade_evidence_is_structured_and_recalculates_score(self):
        self._seed_candidate("PRO-TRADE")
        r=R.add_manual_evidence("PRO-TRADE",R.ManualEvidenceIn(
            evidence_type="importyeti_trade",source_url="https://www.importyeti.com/company/router-additives",
            relation="buyer/importer",counterparty="China Supplier",product_description="Antioxidant 1010",
            shipment_date="2026-09-01",source_country="China",notes="manual public trade evidence",confidence=.8,
            access_basis="public_original",access_authorized=True,record_ref="SYN-ROW",buyer_name="Router Additives",buyer_domain="router.example",direction="import",loading_port="Qingdao",raw_text="Router Additives imported Antioxidant 1010 from Qingdao"))
        self.assertEqual(r["evidence_type"],"importyeti_trade"); self.assertEqual(r["warnings"],[])
        self.assertGreaterEqual(r["v2_score"]["trade_score"],15); self.assertEqual(r["v2_score"]["china_source_score"],10)
        self.assertIn("trade:buyer_product",r["v2_score"]["score_signals"])
        detail=R.get_prospect("PRO-TRADE"); ev=[x for x in detail["evidence"] if x["id"]==r["evidence_id"]][0]
        self.assertEqual(ev["metadata"]["relation"],"buyer_importer"); self.assertEqual(ev["provenance"],"manual:web")

    def test_v309_trade_preview_and_manual_original_row_idempotency(self):
        self._seed_candidate("PRO-TRADE-V309")
        row={"evidence_type":"manual_trade_public","source_url":"https://trade.example/record",
             "access_basis":"licensed_authorized","access_authorized":True,"record_ref":"synthetic-row-1",
             "buyer_name":"Router Additives","buyer_domain":"router.example","direction":"import",
             "relation":"importer","product_description":"HALS-944","shipment_date":"2026-09-01",
             "loading_port":"Qingdao","raw_text":"Router Additives imported HALS-944 from Qingdao"}
        preview=R.preview_trade_records(R.TradeRecordPreviewIn(records=[row,row]))
        self.assertEqual(preview["unique_eligible_shipments"],1,preview["rows"])
        self.assertEqual(preview["writes"],0)
        first=R.add_manual_evidence("PRO-TRADE-V309",R.ManualEvidenceIn(**row))
        again=R.add_manual_evidence("PRO-TRADE-V309",R.ManualEvidenceIn(**row))
        self.assertTrue(again["reused"])
        self.assertEqual(first["evidence_id"],again["evidence_id"])
        with self.assertRaises(HTTPException) as err:
            R.add_manual_evidence("PRO-TRADE-V309",R.ManualEvidenceIn(**{**row,"shipment_date":"2026-09-02"}))
        self.assertEqual(err.exception.status_code,409)

    def test_non_importyeti_trade_url_warns_and_old_manual_evidence_stays_compatible(self):
        self._seed_candidate("PRO-TRADE2")
        r=R.add_manual_evidence("PRO-TRADE2",R.ManualEvidenceIn(evidence_type="importyeti_trade",source_url="https://trade-public.example/record",relation="buyer",product_description="AO 168"))
        self.assertEqual(r["evidence_type"],"manual_trade_public"); self.assertTrue(r["warnings"])
        old=R.add_manual_evidence("PRO-TRADE2",R.ManualEvidenceIn(source_url="https://example.org/public",raw_text="legacy note"))
        self.assertEqual(old["evidence_type"],"manual_public_source")

    def test_trade_evidence_ui_contract(self):
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text()
        self.assertIn('ImportYeti / Trade Evidence',web); self.assertIn('manual_trade_public',web); self.assertIn('Source country / 供应来源国',web); self.assertIn('manual evidence',web)
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text(); self.assertIn('/app.js?v=',index)

    def test_market_reference_upsert_query_and_candidate_score_isolation(self):
        self._seed_candidate("PRO-MKT")
        before=R.get_prospect_score("PRO-MKT")["score"]
        conn=db.get_conn(); before_candidates=conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0]; conn.close()
        payload=R.MarketReferenceIn(country="India",product_code="AO-1010",source_name="Trade Map",source_url="https://www.trademap.org/Index.aspx",period="2025",metric="Import value",value="100",unit="USD million",hs_code="3812",commodity_description="Prepared additives",reporter="India",partner="World",notes="manual public market context")
        first=R.upsert_market_reference(payload); self.assertTrue(first["created"]); self.assertEqual(first["item"]["source_kind"],"trade_map")
        payload.value="120"; second=R.upsert_market_reference(payload); self.assertFalse(second["created"]); self.assertEqual(second["item"]["id"],first["item"]["id"]); self.assertEqual(second["item"]["value"],"120")
        listed=R.list_market_references(country="India",product_code="AO-1010"); self.assertEqual(listed["summary"]["count"],1); self.assertEqual(listed["items"][0]["period"],"2025")
        conn=db.get_conn(); after_candidates=conn.execute("SELECT COUNT(*) FROM prospect_candidates").fetchone()[0]; conn.close(); self.assertEqual(before_candidates,after_candidates)
        after=R.recalculate_prospect_score("PRO-MKT")["score"]; self.assertEqual(before["total_score"],after["total_score"]); self.assertEqual(before["trade_score"],after["trade_score"]); self.assertEqual(before["china_source_score"],after["china_source_score"])

    def test_market_reference_non_target_public_source_and_ui_contract(self):
        r=R.upsert_market_reference(R.MarketReferenceIn(country="Vietnam",category="Antioxidant",source_name="National Customs",source_url="https://customs.example.gov/statistics",period="2025",metric="Imports",value="42",unit="tons"))
        self.assertEqual(r["item"]["source_kind"],"public_official_trade")
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text(); self.assertIn('loadDiscoveryMarketReference',web); self.assertIn('仅辅助选市场，不影响候选评分',web); self.assertIn('/api/discovery/market-references',web)
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text(); self.assertIn('id="prospectMarketReference"',index); self.assertIn('/app.js?v=',index)

    def test_source_roi_api_and_ui_contract(self):
        self._seed_candidate("PRO-ROI")
        conn=db.get_conn()
        try:
            conn.execute("UPDATE prospect_evidence SET evidence_type='web_search_result',raw_text=? WHERE candidate_id='PRO-ROI'",(json.dumps({"provider":"bing_html"}),))
            conn.commit()
        finally: conn.close()
        roi=R.get_discovery_roi(country="UAE",product_code="HALS-944")
        self.assertEqual(roi["status"],"insufficient_data"); self.assertEqual(roi["totals"]["discovered"],1); self.assertFalse(roi["decision_ready"]); self.assertEqual(roi["primary_attribution"][0]["source_key"],"bing_html")
        self.assertEqual(roi["primary_attribution"][0]["maturity"]["stage"],"insufficient_data"); self.assertEqual(roi["roi_maturity"]["early_comparison_min_discovered"],10); self.assertFalse(roi["roi_maturity"]["allocation_enabled"])
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text(); self.assertIn('DS-06 Source ROI',web); self.assertIn('Assisted attribution',web); self.assertIn('不会输出 winner',web); self.assertIn('Early Comparison',web); self.assertIn('不自动调整流量',web); self.assertIn('/api/discovery/roi',web)
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text(); self.assertIn('id="discoveryRoiSummary"',index); self.assertIn('/app.js?v=',index)

    def test_outcome_learning_api_is_read_only_and_keeps_strategy_mutation_disabled(self):
        self._seed_candidate("PRO-OUTCOME")
        conn=db.get_conn()
        try:
            conn.execute(
                "UPDATE prospect_evidence SET evidence_type='web_search_result',raw_text=? WHERE candidate_id='PRO-OUTCOME'",
                (json.dumps({"provider":"bing_html"}),),
            )
            before_changes=conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
            conn.commit()
        finally: conn.close()
        out=R.get_outcome_learning(country="UAE",product_code="HALS-944")
        self.assertEqual(out["version"],"outcome-fact-v1")
        self.assertEqual(out["fact_count"],1)
        self.assertEqual(out["facts"][0]["candidate_id"],"PRO-OUTCOME")
        self.assertEqual(out["dimensions"]["source"][0]["value"],"bing_html")
        self.assertTrue(out["read_only"])
        self.assertFalse(out["strategy_mutation_allowed"])
        conn=db.get_conn()
        try:
            after_changes=conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
        finally: conn.close()
        self.assertEqual(after_changes,before_changes)

    def test_outcome_advisory_api_is_fail_closed_and_never_mutates_settings(self):
        self._seed_candidate("PRO-ADVISORY")
        conn=db.get_conn()
        try:
            conn.execute(
                "UPDATE prospect_evidence SET evidence_type='web_search_result',raw_text=? WHERE candidate_id='PRO-ADVISORY'",
                (json.dumps({"provider":"bing_html"}),),
            )
            before_settings=conn.execute("SELECT COUNT(*) FROM discovery_settings").fetchone()[0]
            before_changes=conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
            conn.commit()
        finally: conn.close()
        out=R.get_outcome_advisory(country="UAE",product_code="HALS-944")
        self.assertEqual(out["version"],"outcome-strategy-advisory-v1")
        self.assertEqual(out["status"],"insufficient_data")
        self.assertFalse(out["global_gate"]["ready"])
        self.assertFalse(out["safety"]["auto_apply"])
        self.assertFalse(out["safety"]["mutates_discovery_settings"])
        self.assertFalse(out["safety"]["mutates_daily_acquisition_policy"])
        self.assertIn("outbound_requires_human_approval",out["safety"]["locked_controls"])
        conn=db.get_conn()
        try:
            after_settings=conn.execute("SELECT COUNT(*) FROM discovery_settings").fetchone()[0]
            after_changes=conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
        finally: conn.close()
        self.assertEqual(after_settings,before_settings)
        self.assertEqual(after_changes,before_changes)

    def test_outcome_stability_api_uses_mature_nonoverlapping_windows_and_never_auto_applies(self):
        self._seed_candidate("PRO-STABILITY")
        conn=db.get_conn()
        try:
            conn.execute(
                "UPDATE prospect_evidence SET evidence_type='web_search_result',raw_text=? WHERE candidate_id='PRO-STABILITY'",
                (json.dumps({"provider":"bing_html"}),),
            )
            before_changes=conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
            conn.commit()
        finally: conn.close()
        out=R.get_outcome_stability(
            as_of="2026-10-04",window_days=30,maturity_lag_days=30,windows=3,
            country="UAE",product_code="HALS-944",
        )
        self.assertEqual(out["version"],"outcome-stability-gate-v1")
        self.assertEqual(out["status"],"insufficient_or_unstable")
        self.assertFalse(out["auto_apply"])
        self.assertEqual(len(out["windows"]),3)
        self.assertEqual(
            [(x["date_from"],x["date_to"]) for x in out["windows"]],
            [("2026-08-05","2026-09-03"),("2026-07-06","2026-08-04"),("2026-06-06","2026-07-05")],
        )
        self.assertEqual(out["stable_apply_candidates"],[])
        self.assertTrue(out["safety"]["reply_rate_basis_required"])
        conn=db.get_conn()
        try: after_changes=conn.execute("SELECT COUNT(*) FROM change_log").fetchone()[0]
        finally: conn.close()
        self.assertEqual(after_changes,before_changes)

    def test_trade_data_decision_api_and_ui_contract(self):
        self._seed_candidate("PRO-TDD")
        d=R.get_trade_data_decision(country="UAE",product_code="HALS-944",provider_candidates="Volza,Panjiva",monthly_cost=399,currency="USD",coverage_notes="manual evaluation input")
        self.assertEqual(d["status"],"defer_insufficient_data"); self.assertFalse(d["decision_ready"]); self.assertEqual(d["provider_candidates"]["names"],["Volza","Panjiva"]); self.assertEqual(d["provider_candidates"]["monthly_cost"],399); self.assertFalse(d["safety"]["auto_enable"]); self.assertFalse(d["safety"]["auto_run"]); self.assertFalse(d["safety"]["customer_mutation"])
        with self.assertRaises(HTTPException): R.get_trade_data_decision(monthly_cost=-1)
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text(); self.assertIn('Trade Data Decision',web); self.assertIn('loadTradeDataDecision',web); self.assertIn('/api/discovery/trade-data-decision',web); self.assertIn('系统不会自动购买、启用或抓取',web)
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text(); self.assertIn('id="tradeDataDecisionSummary"',index); self.assertIn('/app.js?v=',index)

    def test_v311_commercial_feedback_api_read_only(self):
        r=R.get_commercial_feedback_v3("2026-11-24")
        self.assertEqual(r["version"],"commercial-feedback-v3")
        self.assertTrue(r["primary_mutually_exclusive"])
        self.assertEqual(len(r["windows"]),3)
        self.assertEqual(r["recommendations"],[])
        with self.assertRaises(HTTPException) as err:R.get_commercial_feedback_v3("invalid")
        self.assertEqual(err.exception.status_code,400)

    def test_v310_lookalike_routes_fail_closed_on_immature_cohort(self):
        from unittest.mock import patch
        plan=R.preview_lookalike("unknown-profile","Vietnam")
        self.assertFalse(plan["eligible"])
        self.assertIn("maturity_gate_locked",plan["blocked_by"])
        with patch.object(R.DWORK,"wake",side_effect=AssertionError("locked pilot must never wake worker")):
            for confirm,code in ((False,400),(True,409)):
                with self.assertRaises(HTTPException) as err:
                    R.start_lookalike(R.LookalikePilotIn(profile_id="unknown-profile",country="Vietnam",confirm=confirm))
                self.assertEqual(err.exception.status_code,code)
        conn=db.get_conn()
        try:self.assertEqual(conn.execute("SELECT count(*) FROM discovery_runs WHERE created_by='lookalike_pilot'").fetchone()[0],0)
        finally:conn.close()

    def test_ds07_ds08_growth_strategy_api_and_ui_contract(self):
        conn=db.get_conn()
        try:
            before={t:conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("prospect_candidates","customers","tasks","email_outbox","whatsapp_outbox")}
        finally:
            conn.close()
        allocation=R.get_discovery_source_allocation()
        self.assertEqual(allocation["version"],"ds07-source-allocation-v1")
        self.assertFalse(allocation["safety"]["can_disable_source"])
        self.assertTrue(allocation["safety"]["web_search_fallback_locked"])
        enrichment=R.get_trade_enrichment_queue(limit=10)
        self.assertEqual(enrichment["version"],"ds08-trade-enrichment-v1")
        self.assertTrue(enrichment["safety"]["evidence_only"])
        trade_first=R.get_trade_first_readiness()
        self.assertEqual(trade_first["version"],"trade-first-acquisition-gate-v1")
        self.assertFalse(trade_first["safety"]["automatic_acquisition"])
        growth=R.get_growth_readiness()
        self.assertEqual(growth["version"],"hq04-05-growth-readiness-v1")
        self.assertFalse(growth["lookalike"]["expansion_enabled"])
        self.assertFalse(growth["safety"]["timing_changes_hard_gates"])
        conn=db.get_conn()
        try:
            after={t:conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in before}
        finally:
            conn.close()
        self.assertEqual(before,after)
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text()
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text()
        self.assertIn('/api/discovery/source-allocation',web)
        self.assertIn('/api/discovery/trade-enrichment',web)
        self.assertIn('/api/discovery/trade-first',web)
        self.assertIn('/api/discovery/growth-readiness',web)
        self.assertIn('DS-07/08 · Growth Strategy Gates',web)
        self.assertIn('Trade-first Acquisition',web)
        self.assertIn('id="strategyProgressSummary"',index)
        self.assertRegex(index, r'/app\.js\?v=\d+')

    def test_source_registry_api_is_read_only_and_does_not_create_prospects_or_outbox(self):
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,country,region,industry_tags_json,entry_url,access_mode,priority,quality_tier,crawl_health,last_checked_at,last_error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",('SRC-ROUTER-1','Vietnam Plastics Members','association','association_directory','Vietnam','Southeast Asia','[\"plastics\",\"compounder\"]','https://association-source.example/members','internal_profile','high','A','partial',now,'profile links need second hop',now,now))
            before={t:conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('prospect_candidates','customers','email_outbox','whatsapp_outbox')}
            conn.commit()
        finally: conn.close()
        out=R.list_discovery_source_registry(country='Vietnam',source_type='association',enabled=0)
        self.assertEqual(out['version'],'source-registry-v1');self.assertEqual(out['summary']['total'],1);self.assertEqual(len(out['items']),1)
        item=out['items'][0];self.assertEqual(item['id'],'SRC-ROUTER-1');self.assertEqual(item['industry_tags'],['plastics','compounder']);self.assertFalse(item['is_enabled']);self.assertTrue(item['source_only']);self.assertEqual(item['crawl_health'],'partial')
        self.assertTrue(out['read_only_health']);self.assertFalse(out['discovery_consumes_registry']);self.assertFalse(out['safety']['outbound_side_effects'])
        with self.assertRaises(HTTPException): R.list_discovery_source_registry(enabled=2)
        conn=db.get_conn()
        try: after={t:conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in before}
        finally: conn.close()
        self.assertEqual(before,after)
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text();self.assertIn('Source Registry',web);self.assertIn('DS-04 Pilot',web);self.assertIn('每个 Source 每 Run 最多 5 个公司域名',web)

    def test_source_pilot_api_is_read_only(self):
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute(
                """INSERT INTO discovery_source_registry(
                   id,source_name,source_type,provider_type,country,entry_url,
                   access_mode,is_enabled,quality_tier,crawl_health,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?,1,'A','healthy',?,?)""",
                ('SRC-PILOT-TEST','Pilot Expo','exhibition','exhibition_directory',
                 'Vietnam','https://pilot-source.example/exhibitors','static_html',now,now),
            )
            before={t:conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                    for t in ('prospect_candidates','customers','email_outbox','whatsapp_outbox')}
            conn.commit()
        finally:
            conn.close()
        out=R.get_discovery_source_pilot()
        self.assertEqual(out['version'],'ds04-source-pilot-v2')
        self.assertEqual(out['prefilter_version'],'buyer-icp-prefilter-v1')
        self.assertTrue(out['safety']['buyer_icp_prefilter'])
        self.assertTrue(out['safety']['uncertain_passes_to_research'])
        self.assertIn('SRC-PILOT-TEST',out['enabled_source_ids'])
        self.assertFalse(out['safety']['auto_first_touch'])
        conn=db.get_conn()
        try:
            after={t:conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in before}
        finally:
            conn.close()
        self.assertEqual(before,after)

    def test_source_quality_api_and_ui_are_read_only(self):
        conn=db.get_conn()
        try:
            before={t:conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                    for t in ('prospect_candidates','customers','email_outbox','whatsapp_outbox','tasks')}
        finally:
            conn.close()
        out=R.get_discovery_source_quality()
        self.assertEqual(out['version'],'ds05-source-quality-v1')
        self.assertTrue(out['safety']['read_only'])
        self.assertTrue(out['safety']['advisory_only'])
        self.assertTrue(out['safety']['early_quality_ranking_only'])
        self.assertFalse(out['safety']['auto_enable_disable'])
        self.assertFalse(out['safety']['outbound_side_effects'])
        self.assertIsInstance(out['sources'],list)  # empty test registry is valid
        web=(__import__('pathlib').Path(__file__).parent.parent/'web'/'app.js').read_text()
        index=(__import__('pathlib').Path(__file__).parent.parent/'web'/'index.html').read_text()
        self.assertIn('/api/discovery/source-quality',web)
        self.assertIn('来源质量与运行状态',web)
        self.assertIn('sourceQualityLossHtml',web)
        self.assertIn('当前这些登记来源尚无正式入库客户',web)
        self.assertIn('样本不足',web)
        self.assertIn('历史异常',web)
        self.assertIn('sourceQualityV3Link',web)
        self.assertIn('unique_observed_domains',web)
        self.assertIn('排序分',web)
        self.assertIn('id="sourceQualityDashboard"',index)
        self.assertIn('累计扫描记录 → 预筛 → 官网 → Research → Buyer ICP → Contactable → Qualified → Promoted',index)
        conn=db.get_conn()
        try:
            after={t:conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in before}
        finally:
            conn.close()
        self.assertEqual(before,after)

    def test_rejected_cannot_promote_and_bad_manual_url_rejected(self):
        self._seed_candidate("PRO-R2", "discovered")
        R.reject("PRO-R2")
        with self.assertRaises(HTTPException) as ctx:
            R.promote("PRO-R2")
        self.assertEqual(ctx.exception.status_code, 409)
        with self.assertRaises(HTTPException) as ctx2:
            R.add_manual_evidence("PRO-R2", R.ManualEvidenceIn(source_url="not-a-url"))
        self.assertEqual(ctx2.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
