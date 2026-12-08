"""Comprehensive unit & real isolated PG17 verification for Prospect Conversion
Optimization v1 (R2, R3, R4, R5, P0-E, P1-01/P1-02 Wave rotation, and full
research_only_admission lifecycle).
"""
from __future__ import annotations

from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

SERVER_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVER_DIR.parent
for p in (str(SERVER_DIR), str(ROOT_DIR), str(ROOT_DIR / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_work_service as AWS  # noqa: E402
import daily_acquisition_controller as DAC  # noqa: E402
import database_access as DB_ACCESS  # noqa: E402
import db  # noqa: E402
import lanjing_contact_priority as PURPOSE  # noqa: E402
import prospect_buyer_icp_v3 as ICP  # noqa: E402
import prospect_category_production as PCP  # noqa: E402
import prospect_contact_service as PCS  # noqa: E402
import prospect_continuity_reconcile as RECON  # noqa: E402
import prospect_discovery_run_service as RUN  # noqa: E402
import prospect_first_touch_v3 as FT  # noqa: E402
import prospect_identity_risk as IDENTITY_RISK  # noqa: E402
import prospect_post_promotion_v3 as POST  # noqa: E402
import prospect_procurement_first_v3 as STAGE  # noqa: E402
import prospect_product_readiness_v3 as PRODUCT  # noqa: E402
import prospect_promotion_service as PPS  # noqa: E402
import prospect_website_research as PWR  # noqa: E402
import test_prospect_category_production as FIXTURE  # noqa: E402

_PG17_CANDIDATES = (
    ROOT_DIR / "runtime" / "pg_rehearsal" / "pg17" / "install" / "bin",
    Path("/Users/liyuekun/chem_research/customer-crm/runtime/pg_rehearsal/pg17/install/bin"),
    Path("/Users/liyuekun/chem_research/customer-crm/runtime/pg17_prod/pg17/install/bin"),
)
PG17_BIN = next((p for p in _PG17_CANDIDATES if (p / "initdb").exists()), None)


class ProspectConversionOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)

    # ------------------------------------------------------------------
    # R2: Structured block codes prevent wording-drift deadlock in PCP
    # ------------------------------------------------------------------
    def test_r2_structured_block_codes_and_wording_resilience(self):
        t = FIXTURE.ProductionCategoryTests("test_real_human_signature_creates_only_crm_customer_and_contact")
        t.setUp()
        self.addCleanup(t.conn.close)
        with mock.patch.dict(os.environ, {"CRM_PROSPECT_CATEGORY_RESEARCH_V2": "0"}):
            guard = PPS.promotion_guard(t.conn, "PRO-PROD")
            self.assertFalse(guard["automatic_can_promote"])
            self.assertIn(PRODUCT.BLOCK_MISSING_PRODUCT_OR_CATEGORY_EVIDENCE, guard["hard_block_codes"])
            ev = PCP.evaluate(t.conn, dict(t.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-PROD'").fetchone()), guard, now=db.now_str())
            self.assertTrue(ev["eligible"], ev["reasons"])

            # Mutate the human message text while keeping structured code: PCP MUST STILL PASS
            mutated_guard = dict(guard)
            mutated_guard["hard_blocks"] = ["全新改写后的产品证据提示文案"]
            mutated_guard["hard_block_entries"] = [
                {"code": PRODUCT.BLOCK_MISSING_PRODUCT_OR_CATEGORY_EVIDENCE, "message": "全新改写后的产品证据提示文案"}
            ]
            ev2 = PCP.evaluate(t.conn, dict(t.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-PROD'").fetchone()), mutated_guard, now=db.now_str())
            self.assertTrue(ev2["eligible"], ev2["reasons"])

            # Non-category hard block (e.g. duplicate CRM customer) MUST STILL REJECT
            dup_guard = dict(guard)
            dup_guard["hard_block_entries"] = [
                {"code": PRODUCT.BLOCK_MISSING_PRODUCT_OR_CATEGORY_EVIDENCE, "message": "缺少具体产品匹配或已核实的官网业务类别证据"},
                {"code": PRODUCT.BLOCK_DUPLICATE_CRM_CUSTOMER, "message": "CRM 已存在匹配客户 CUS-0084"},
            ]
            ev3 = PCP.evaluate(t.conn, dict(t.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-PROD'").fetchone()), dup_guard, now=db.now_str())
            self.assertFalse(ev3["eligible"])
            self.assertIn("CRM 已存在匹配客户 CUS-0084", ev3["reasons"])

    # ------------------------------------------------------------------
    # R3: Identity hygiene + explicit grade with unknown buyer_fit
    # ------------------------------------------------------------------
    def test_r3_identity_risk_catches_email_postal_and_search_noise(self):
        self.assertTrue(IDENTITY_RISK.needs_repair("Mondini Cavi support@gazolin.com mondini@mondini.com Viale del Lavoro 13, 37013", "mondini.com"))
        self.assertTrue(IDENTITY_RISK.needs_repair("MLPlastics GmbH in Hamburg Search for", "mlplastics.de"))
        self.assertFalse(IDENTITY_RISK.needs_repair("BORMIOLI PHARMA SPA", "bormiolipharma.com"))
        self.assertFalse(IDENTITY_RISK.needs_repair("BREVI-PLAST SRL", "breviplast.it"))
        self.assertFalse(IDENTITY_RISK.needs_repair("MCC Menssing", "mcc-hamburg.de"))
        self.assertTrue(IDENTITY_RISK.needs_repair("Luxchem Group of Companies Luxchem Group has", "luxchem.com.my"))
        self.assertTrue(IDENTITY_RISK.needs_repair("A Specialty Rubber Compounding Partner", "saiko.my"))
        self.assertTrue(IDENTITY_RISK.needs_repair("\ufeff Strona główna", "argusjm.pl"))
        self.assertTrue(IDENTITY_RISK.needs_repair("Latex Compound, Flame Retardant, Latex Adhesives, Textile Coating", "polymers.co.uk"))
        self.assertTrue(IDENTITY_RISK.needs_repair("a world of trust", "onyxgate-ksa.com"))
        self.assertTrue(IDENTITY_RISK.needs_repair("CÔNG TY CỔ PHẦN HÓA NHỰA VIỆT TRUNG Hotline", "vtplas.vn"))
        self.assertTrue(IDENTITY_RISK.needs_repair("Us Padmavati Plastic Industries Padmavati Plastic Industries", "padmavatiplastic.com"))
        self.assertTrue(IDENTITY_RISK.needs_repair("Company IP FAB", "ip-fab.com"))
        self.assertTrue(IDENTITY_RISK.needs_repair("Industry The Zanardi Group", "zanardigroup.com"))
        self.assertFalse(IDENTITY_RISK.needs_repair("Luxchem Group", "luxchem.com.my"))
        self.assertFalse(IDENTITY_RISK.needs_repair("Hanpak", "hanpak.com.vn"))
        self.assertFalse(IDENTITY_RISK.needs_repair("ASEP Industries", "asepindustries.com.my"))
        self.assertFalse(IDENTITY_RISK.needs_repair("Polymerteam", "polymerteam.com"))
        # Multilingual sales mailboxes & template placeholder domains must be blocked for cold outreach
        for sales_mail in (
            "vendas@silverpolymer.com.br",
            "ventas@agama.com.mx",
            "ventasmx@polidinamica.com",
            "saikosales@saiko.my",
            "obchod@extraplast.cz",
            "vertrieb@polycomp.de",
            "vendite@acmeplastic.it",
            "ventes@chimie.fr",
        ):
            self.assertEqual(PURPOSE.classification({"email": sales_mail}), "sales_department", sales_mail)
            self.assertFalse(PURPOSE.cold_referral_eligible({"email": sales_mail}), sales_mail)
            self.assertFalse(PURPOSE.prospect_referral_eligible({"email": sales_mail}), sales_mail)
        self.assertNotEqual(PURPOSE.classification({"email": "rosales@acmeplastic.it", "name": "Carlos Rosales"}), "sales_department")
        self.assertEqual(PURPOSE.nonbuyer_purpose({"email": "info@yourdomain.com"}), "placeholder_template_domain")
        self.assertEqual(PURPOSE.classification({"email": "info@yourdomain.com"}), "unsuitable")
        self.assertFalse(PURPOSE.cold_referral_eligible({"email": "info@yourdomain.com"}))
        self.assertFalse(PURPOSE.prospect_referral_eligible({"email": "info@yourdomain.com"}))

    # ------------------------------------------------------------------
    # R4: Departmental mailbox acceptance + info@ anti-mislabelling + same-domain
    # ------------------------------------------------------------------
    def test_r4_business_purpose_preserved_and_info_not_mislabeled(self):
        # 1) Website scraper must NOT attach adjacent "Sales:" title onto info@hailinhplastic.com
        page = {
            "url": "https://hailinhplastic.com/",
            "page_type": "homepage",
            "text": "Contact our team. Sales: sales02@hailinhplastic.com, sales03@hailinhplastic.com, info@hailinhplastic.com",
        }
        extracted = PWR._contact_candidates(page)
        by_email = {c.get("email"): c for c in extracted if c.get("email")}
        self.assertIn("info@hailinhplastic.com", by_email)
        self.assertIn("sales02@hailinhplastic.com", by_email)
        self.assertIsNone(by_email["info@hailinhplastic.com"].get("job_title"))
        self.assertEqual(by_email["info@hailinhplastic.com"].get("role_type"), "general")
        self.assertTrue(by_email["info@hailinhplastic.com"].get("is_gateway"))
        # sales02@ MUST remain sales_referral and prohibited!
        self.assertEqual(by_email["sales02@hailinhplastic.com"].get("role_type"), "sales_referral")
        self.assertFalse(PURPOSE.prospect_referral_eligible(by_email["sales02@hailinhplastic.com"]))

        # 2) upsert_contact also defends shared company info@ from loose scraped job_title='sales'
        #    while keeping explicit PRODUCT_SALES_PAGE and sales@ strictly prohibited.
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,created_at,updated_at)
               VALUES('PRO-HL','Hai Linh Plastic','hai linh plastic','Vietnam','Vietnam','confirmed',
               'https://hailinhplastic.com','hailinhplastic.com','target_buyer','discovered',?,?)""",
            (db.now_str(), db.now_str()),
        )
        saved_info = PCS.upsert_contact(self.conn, "PRO-HL", {
            "email": "info@hailinhplastic.com", "job_title": "sales",
            "source_type": "company_homepage", "source_url": "https://hailinhplastic.com/",
            "source_text": "Contact info@hailinhplastic.com", "confidence": 0.72, "is_gateway": True,
        })
        self.assertEqual(saved_info["role_type"], "general")
        self.assertTrue(PURPOSE.prospect_referral_eligible(saved_info))

        saved_sales = PCS.upsert_contact(self.conn, "PRO-HL", {
            "email": "sales@hanmicable.com", "job_title": "sales",
            "source_type": "company_homepage", "source_url": "https://hanmicable.com/",
            "source_text": "Sales sales@hanmicable.com", "confidence": 0.78,
        })
        self.assertEqual(saved_sales["role_type"], "sales_referral")
        self.assertFalse(PURPOSE.prospect_referral_eligible(saved_sales))

        # 3) Departmental mailboxes preserve distinct purpose priority:
        #    purchasing@ (procurement_department) > technical@ (technical_department) > info@ (general_inquiry)
        proc_ct = {
            "email": "purchasing@hmgpaint.com", "name": None, "role_type": "procurement",
            "source_type": "company_contact_page", "source_url": "https://hmgpaint.com/contact",
            "confidence": 0.75, "is_gateway": True, "verification_status": "likely",
        }
        tech_ct = {
            "email": "technical@hmgpaint.com", "name": None, "role_type": "technical",
            "source_type": "company_homepage", "source_url": "https://hmgpaint.com/",
            "confidence": 0.75, "is_gateway": True, "verification_status": "likely",
        }
        info_ct = {
            "email": "info@hmgpaint.com", "name": None, "role_type": "general",
            "source_type": "company_homepage", "source_url": "https://hmgpaint.com/",
            "confidence": 0.72, "is_gateway": True, "verification_status": "likely",
        }
        self.assertEqual(PURPOSE.classification(proc_ct), "procurement_department")
        self.assertEqual(PURPOSE.classification(tech_ct), "technical_department")
        self.assertEqual(PURPOSE.classification(info_ct), "general_inquiry")
        self.assertLess(PURPOSE.priority(proc_ct), PURPOSE.priority(tech_ct))
        self.assertLess(PURPOSE.priority(tech_ct), PURPOSE.priority(info_ct))
        # Both departmental mailboxes pass _strict_auto_accept while retaining distinct role_type
        self.assertTrue(AWS._strict_auto_accept(proc_ct))
        self.assertTrue(AWS._strict_auto_accept(tech_ct))
        self.assertTrue(AWS._strict_auto_accept(info_ct))
        self.assertEqual(tech_ct["role_type"], "technical")  # never flattened to procurement!

        # 4) Cross-domain email scraped on official page MUST be rejected by _strict_auto_accept
        cross_domain = {
            "email": "support@gazolin.com", "name": None, "role_type": "general",
            "source_type": "company_homepage", "source_url": "https://www.mondini.com/",
            "confidence": 0.80, "is_gateway": True, "verification_status": "likely",
        }
        self.assertFalse(AWS._strict_auto_accept(cross_domain))

    # ------------------------------------------------------------------
    # P1-01 & P1-02: Wave dynamic rotation within 2-3 query cap + wave stats
    # ------------------------------------------------------------------
    def test_p1_wave_dynamic_interleaving_and_attribution_stats(self):
        self.conn.execute("UPDATE discovery_products SET is_active=1")
        now = dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0)
        wave0 = ICP.plan(self.conn, "Germany", ["AO-1010"], as_of=now)
        self.assertTrue(all(q["wave"] == 0 for q in wave0))

        # Execute 5 Wave-0 queries with explicit per-query duplicate_hits -> unlocks Wave-1/2
        run = RUN.create_run(self.conn, product_codes=["AO-1010"], country="Germany", created_by="daily_acquisition")
        stamp = (now - dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        outcomes = [
            {"query": q["query"], **ICP.lineage(q), "status": "success", "result_count": 10, "duplicate_hits": 8, "duplicate_hits_measured": True}
            for q in wave0[:5]
        ]
        # Legacy outcome WITHOUT duplicate_hits must stay in estimated_legacy_duplicate_hits,
        # NOT pollute real duplicate_rate!
        outcomes.append({"query": "legacy query germany", "intent_version": ICP.VERSION, "status": "success", "result_count": 10})
        self.conn.execute(
            "UPDATE discovery_runs SET status='completed', started_at=?, completed_at=?, progress_json=?, funnel_stats_json=? WHERE id=?",
            (stamp, stamp, json.dumps({"v3_query_outcomes": outcomes}), json.dumps({"search_result": 60, "existing_prospect_already_matched": 45}), run["id"]),
        )
        # Seed 2 customers + 2 candidates from this run:
        # - PRO-W-R5: R5 duplicate archived (rejected + crm_customer_id set) -> MUST NOT count as promoted!
        # - PRO-W-REAL: genuine promoted_to_crm with change_log event -> MUST count as promoted = 1!
        self.conn.execute(
            "INSERT INTO customers(id,name,country,domain,status,owner_user_id,created_at,updated_at) VALUES('CUS-EXIST','Deifel','德国','deifel.de','已发邮件','usr_alex',?,?)",
            (stamp, stamp),
        )
        self.conn.execute(
            "INSERT INTO customers(id,name,country,domain,status,owner_user_id,created_at,updated_at) VALUES('CUS-NEW','RealBuyer GmbH','德国','realbuyer.de','待背调','usr_alex',?,?)",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,discovery_run_id,company_name,normalized_name,country,target_country,
               buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-W-R5',?,'Deifel','deifel','Germany','Germany','target_buyer','rejected','CUS-EXIST',?,?)""",
            (run["id"], stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-W-R5','PRO-W-R5','web_search_result','https://deifel.de',?,?)""",
            (json.dumps({"wave": 1, "intent_version": ICP.VERSION}), stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,discovery_run_id,company_name,normalized_name,country,target_country,
               buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-W-REAL',?,'RealBuyer GmbH','realbuyer gmbh','Germany','Germany','target_buyer','promoted_to_crm','CUS-NEW',?,?)""",
            (run["id"], stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-W-REAL','PRO-W-REAL','web_search_result','https://realbuyer.de',?,?)""",
            (json.dumps({"wave": 1, "intent_version": ICP.VERSION}), stamp),
        )
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,reason,actor,changed_at)
               VALUES('prospect_candidates','PRO-W-REAL','discovery_status','discovered','promoted_to_crm','real promotion','daily_acquisition',?)""",
            (stamp,),
        )
        self.conn.commit()

        # Under a real 3-query cap, the top 3 planned queries MUST cover multiple waves & scenes
        next_plan = ICP.plan(self.conn, "Germany", ["AO-1010"], as_of=now)
        top3_waves = [q["wave"] for q in next_plan[:3]]
        top3_scenes = [q["buyer_icp"] for q in next_plan[:3]]
        self.assertEqual(set(top3_waves), {0, 1, 2})
        self.assertEqual(len(set(top3_scenes)), 3)
        self.assertIn(top3_waves[0], {1, 2})

        # Verify real measured duplicate_rate vs legacy estimate & real promotion count (not R5!)
        perf = ICP.wave_performance(self.conn, country="Germany", as_of=now, days=14)
        self.assertEqual(perf["0"]["executed_queries"], 5)
        self.assertEqual(perf["0"]["duplicate_or_existing_hits"], 40)
        self.assertEqual(perf["0"]["duplicate_rate"], 0.8)
        self.assertEqual(perf["0"]["duplicate_rate_source"], "measured_per_query")
        self.assertEqual(perf["legacy_unknown"]["executed_queries"], 1)
        self.assertIsNone(perf["legacy_unknown"]["duplicate_rate"])
        self.assertEqual(perf["legacy_unknown"]["duplicate_rate_source"], "unmeasured_legacy_only")
        self.assertGreater(perf["legacy_unknown"]["estimated_legacy_duplicate_hits"], 0)
        # Wave 1 has 2 candidates (1 R5 rejected with crm_customer_id + 1 real promoted) -> promoted_to_crm MUST be 1!
        self.assertEqual(perf["1"]["new_candidates"], 2)
        self.assertEqual(perf["1"]["promoted_to_crm"], 1)

        # Also verify RUN.execute_run records real measured per-query duplicate_hits
        run2 = RUN.create_run(
            self.conn, product_codes=["AO-1010"], country="Germany",
            created_by="daily_acquisition", candidate_limit=1,
            strategy_context={"supply_recovery": {"web_search_only": True}, "qg04_quality": {"enabled": True, "search_query_cap": 1}},
        )
        res2 = RUN.execute_run(
            self.conn, run2["id"],
            searcher=lambda *a, **k: [
                {"title": "Deifel GmbH - Polymer Masterbatch Manufacturer", "url": "https://deifel.de/", "description": "Deifel GmbH is a masterbatch and polymer compounding manufacturer in Germany."},
                {"title": "Deifel GmbH - Products", "url": "https://deifel.de/products", "description": "Polymer masterbatch compounding factory in Germany."},
            ],
            researcher=lambda *_: {"pages": [], "combined_text": ""},
        )
        exec_outs = [o for o in (res2["progress"].get("v3_query_outcomes") or []) if o.get("status") == "success"]
        self.assertTrue(exec_outs)
        self.assertTrue(exec_outs[0].get("duplicate_hits_measured"))
        self.assertGreaterEqual(int(exec_outs[0].get("duplicate_hits") or 0), 1)

    # ------------------------------------------------------------------
    # Country priority reuse in _promotable_ids (NO hardcoded lists)
    # ------------------------------------------------------------------
    def test_promotable_ids_reuses_discovery_countries_priority(self):
        self.conn.execute("UPDATE discovery_countries SET priority='low', is_enabled=0 WHERE country='India'")
        self.conn.execute("UPDATE discovery_countries SET priority='high', is_enabled=1 WHERE country='Germany'")
        ranks = DAC._country_promotion_priority_map(self.conn)
        self.assertEqual(ranks["germany"], 0)
        self.assertEqual(ranks["india"], 3)

    # ------------------------------------------------------------------
    # R5: Strict same-operating-entity dedupe (skip cross-country subsidiaries)
    # ------------------------------------------------------------------
    def test_r5_same_entity_reconcile_skips_cross_country_subsidiaries(self):
        stamp = db.now_str()
        # Same entity: Deifel Germany
        self.conn.execute(
            "INSERT INTO customers(id,name,country,domain,status,owner_user_id,created_at,updated_at) VALUES('CUS-D1','Deifel GmbH','德国','deifel-masterbatch.de','已发邮件','usr_alex',?,?)",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,created_at,updated_at)
               VALUES('PRO-D1','Deifel','deifel','Germany','Germany','confirmed','https://deifel-masterbatch.de','deifel-masterbatch.de','target_buyer','discovered',?,?)""",
            (stamp, stamp),
        )
        # Different country subsidiary: Americhem US vs India -> MUST SKIP!
        self.conn.execute(
            "INSERT INTO customers(id,name,country,domain,status,owner_user_id,created_at,updated_at) VALUES('CUS-A1','Americhem India','印度','americhem.com','待背调','usr_alex',?,?)",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,created_at,updated_at)
               VALUES('PRO-A1','Americhem','americhem','United States','United States','confirmed','https://americhem.com','americhem.com','target_buyer','discovered',?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()

        res = RECON.reconcile_confirmed_duplicates(self.conn, apply=True)
        self.assertEqual(res["confirmed_count"], 1)
        self.assertEqual(res["skipped_count"], 1)
        self.assertEqual(res["archived_count"], 1)
        self.assertEqual(res["crm_customers_modified"], 0)
        self.assertEqual(res["new_promotions_counted"], 0)

        p_d1 = dict(self.conn.execute("SELECT discovery_status, crm_customer_id FROM prospect_candidates WHERE id='PRO-D1'").fetchone())
        self.assertEqual(p_d1["discovery_status"], "rejected")
        self.assertEqual(p_d1["crm_customer_id"], "CUS-D1")
        # Formal CRM customer untouched!
        c_d1 = dict(self.conn.execute("SELECT status, owner_user_id FROM customers WHERE id='CUS-D1'").fetchone())
        self.assertEqual(c_d1["status"], "已发邮件")
        # Cross-country subsidiary untouched!
        p_a1 = dict(self.conn.execute("SELECT discovery_status, crm_customer_id FROM prospect_candidates WHERE id='PRO-A1'").fetchone())
        self.assertEqual(p_a1["discovery_status"], "discovered")
        self.assertIsNone(p_a1["crm_customer_id"])

        # Idempotent second run -> 0 archived
        res2 = RECON.reconcile_confirmed_duplicates(self.conn, apply=True)
        self.assertEqual(res2["archived_count"], 0)

        # Same domain + same country WITHOUT brand/email/phone corroboration MUST be rejected!
        self.conn.execute(
            "INSERT INTO customers(id,name,country,domain,status,owner_user_id,created_at,updated_at) VALUES('CUS-GRP','Alpha Holdings GmbH','德国','shared-group.de','待背调','usr_alex',?,?)",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,created_at,updated_at)
               VALUES('PRO-GRP','Beta Elastomers','beta elastomers','Germany','Germany','confirmed','https://shared-group.de','shared-group.de','target_buyer','discovered',?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()
        res3 = RECON.reconcile_confirmed_duplicates(self.conn, apply=False, candidate_ids=["PRO-GRP"])
        self.assertEqual(res3["confirmed_count"], 0)
        self.assertEqual(res3["skipped_count"], 1)
        self.assertEqual(res3["skipped"][0]["reason"], "insufficient_entity_corroboration_beyond_domain_country")

    # ------------------------------------------------------------------
    # P0-P2 targeted fixes: official MX bridge, first-party MX note proof,
    # non-person marketing phrase filter, and Hunter Discover AI post_link
    # ------------------------------------------------------------------
    def test_p0_p1_p2_mx_source_proof_nonperson_filter_and_hunter_link(self):
        import prospect_procurement_first_v3 as PF
        import emailcheck as EC

        # P1: non-person marketing phrases filtered while real names pass
        for bad in (
            "High Quality High", "Hong Kong High", "Years Experience High",
            "You Can Trust", "Home Products", "Southern Products", "Speciality Chemical",
        ):
            self.assertTrue(PF.is_nonperson_marketing_name(bad), bad)
        for good in ("Popa Daniel", "Claudia Butusina", "Peter Nemitz", "Tang Ying See", "Markus Schöppner"):
            self.assertFalse(PF.is_nonperson_marketing_name(good), good)

        stamp = db.now_str()
        # P0 Half A: promoted research-only customer with verify_result=NULL official email + done_no_buyer
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,notes,created_at,updated_at)
               VALUES('CUS-P0A','Hanpak','越南','hanpak.com.vn','待背调','usr_alex','Prospect Discovery','PRO-P0A','research_only',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-P0A','Hanpak','hanpak','Vietnam','Vietnam','confirmed','https://hanpak.com.vn','hanpak.com.vn','target_buyer','promoted_to_crm','CUS-P0A',?,?)""",
            (stamp, stamp),
        )
        quote = "Hanpak manufactures PE stretch film and agricultural film in Vietnam."
        self.conn.execute(
            "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at) VALUES('PEV-P0A-1','PRO-P0A','website_page','https://hanpak.com.vn/products',?,0.9,'website_research',?)",
            (quote, stamp),
        )
        self.conn.execute(
            "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at) VALUES('PEV-P0A-2','PRO-P0A','provider_triage','https://hanpak.com.vn/products',?,0.9,'agent_provider_triage_v1',?)",
            (json.dumps({"decision": "relevant_buyer", "auto_relevant": True, "evidence_refs": [{"source_url": "https://hanpak.com.vn/products", "excerpt": quote}]}), stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(id,candidate_id,role_type,email,is_gateway,source_type,source_url,source_text,
               confidence,verification_status,is_primary,created_at,updated_at)
               VALUES('PCO-P0A','PRO-P0A','general','info@hanpak.com.vn',1,'company_contact_page','https://hanpak.com.vn/contact','Contact info@hanpak.com.vn',0.85,'accepted',1,?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,role_class,email,verify_result,email_mx,verified_at,is_do_not_send,source,notes)
               VALUES('CON-P0A','CUS-P0A','general','info@hanpak.com.vn',NULL,NULL,NULL,0,'Prospect Discovery / company_contact_page','Contact info@hanpak.com.vn')""",
        )
        # Also seed a garbage marketing no-email contact -> must NOT pollute hints
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,verify_result,is_do_not_send,source)
               VALUES('CON-P0A-DIRTY','CUS-P0A','High Quality High','Quality','技术研发',NULL,'待核验',0,'External Agent API:public_procurement_research:https://hanpak.com.vn/')""",
        )
        self.conn.execute(
            "INSERT INTO crm_prospect_research_snapshots(customer_id,candidate_id,version,snapshot_json,snapshot_hash,evidence_count,captured_at) VALUES('CUS-P0A','PRO-P0A','v1',?,'hp0a',2,?)",
            (json.dumps({"product_admission_v3": {"research_only": True}}), stamp),
        )
        self.conn.execute(
            "INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,queries_json,created_at,updated_at) VALUES('CUS-P0A','v1','done_no_buyer',1,?,?,?)",
            (json.dumps([{"category": "ai_live_public_source", "status": "completed"}]), stamp, stamp),
        )
        self.conn.execute(
            "INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) VALUES('prospect_candidates','PRO-P0A','discovery_status','discovered','promoted_to_crm','daily_acquisition','test',?)",
            (stamp,),
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,created_at,updated_at)
               VALUES('TSK-P0A','CUS-P0A','V3 采购等待',?,'action','B','open',0,?,?,0,?,?)""",
            (stamp[:10], POST.TYPE, POST.WAIT, stamp, stamp),
        )

        # P0 Half B: Balcar-like first-party named procurement contact whose verify_note is 'MX 可达' + '证据等级：已读取源页面'
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,notes,created_at,updated_at)
               VALUES('CUS-P0B','Balcar','罗马尼亚','balcar.ro','待背调','usr_alex','Prospect Discovery','PRO-P0B','research_only',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-P0B','Balcar','balcar','Romania','Romania','confirmed','https://balcar.ro','balcar.ro','target_buyer','promoted_to_crm','CUS-P0B',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,verify_result,email_mx,verified_at,verify_note,is_do_not_send,source,notes)
               VALUES('CON-P0B','CUS-P0B','Popa Daniel','Purchasing','采购','daniel.popa@balcar.ro','通过',1,?,'MX 可达',0,
                      'External Agent API:public_procurement_research:https://balcar.ro/',
                      '来源：https://balcar.ro/\n证据：Popa Daniel Purchasing & Logistic daniel.popa@balcar.ro\n证据等级：已读取源页面')""",
            (stamp,),
        )

        # P2: Hunter Discover AI customer stuck in v3_business_evidence_review with promotion_link_unverified
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,notes,created_at,updated_at)
               VALUES('CUS-P2H','SAM-A C&I','韩国','samacni.co.kr','待背调','usr_alex','Hunter Discover AI','PRO-P2H','hunter',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-P2H','SAM-A C&I','sam-a c&i','South Korea','South Korea','confirmed','https://samacni.co.kr','samacni.co.kr','target_buyer','promoted_to_crm','CUS-P2H',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,note,created_at,updated_at)
               VALUES('TSK-P2H','CUS-P2H','V3 证据补充',?,'action','B','open',0,?,?,'P0-E\nV3 post-promotion: promotion_link_unverified',?,?)""",
            (stamp[:10], POST.TYPE, POST.REVIEW, stamp, stamp),
        )
        self.conn.commit()

        with mock.patch.dict(os.environ, {"CRM_PROSPECT_PROCUREMENT_FIRST_V3": "1", "CRM_PROSPECT_POST_PROMOTION_V3": "1", "CRM_PROSPECT_CATEGORY_RESEARCH_V2": "1"}):
            # Verify P0 Half B source_proof & buyer_route_ready
            a_b = PF.assessment(self.conn, "CUS-P0B")
            self.assertEqual(a_b["state"], "buyer_route_ready")
            self.assertEqual(a_b["selected_contact_id"], "CON-P0B")

            # Verify P2 linked recognizes Hunter Discover AI
            self.assertIsNotNone(PF.linked(self.conn, "CUS-P2H"))

            # Run POST.reconcile with mocked DNS MX check -> P0A advances to v3_commercial_review, P2H reopens to DUE!
            with mock.patch.object(EC, "check", return_value={"result": "通过", "mx_status": "ok", "note": "MX 可达"}):
                rec = POST.reconcile(self.conn, limit=20)
            self.assertGreaterEqual(rec["counts"].get("official_contact_mx_checked", 0), 1)
            self.assertGreaterEqual(rec["counts"].get("routed_to_commercial_review", 0), 1)
            self.assertGreaterEqual(rec["counts"].get("reopened_after_link_fix", 0), 1)

            t_p0a = dict(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-P0A'").fetchone())
            self.assertEqual(t_p0a["processing_state"], POST.COMMERCIAL_REVIEW)
            c_p0a = dict(self.conn.execute("SELECT verify_result, email_mx FROM contacts WHERE id='CON-P0A'").fetchone())
            self.assertEqual(c_p0a["verify_result"], "通过")
            self.assertEqual(c_p0a["email_mx"], 1)
            a_p0a = PF.assessment(self.conn, "CUS-P0A")
            self.assertEqual(a_p0a["named_leads_without_ready_email"], [])

            t_p2h = dict(self.conn.execute("SELECT processing_state FROM tasks WHERE id='TSK-P2H'").fetchone())
            self.assertEqual(t_p2h["processing_state"], POST.DUE)

    # ------------------------------------------------------------------
    # Real FastAPI HTTP Auth & RBAC test (anonymous 401, wrong sales 403,
    # owning sales 200, admin 200) — NEVER defaults to Alex!
    # ------------------------------------------------------------------
    def test_http_commercial_review_auth_and_ownership_rbac(self):
        from fastapi.testclient import TestClient
        import app as APP_MOD
        import company_runtime_scope as COMPANY_SCOPE
        import multi_sales_identity as MSI
        import sales_auth_context as SALES_AUTH

        secret = "test-commercial-review-secret-32bytes"
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "http_auth_test.db"
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            db.init_db(conn)
            MSI.seed_bootstrap(conn)
            stamp = db.now_str()
            # Ensure a second non-admin sales employee exists
            conn.execute(
                """INSERT OR REPLACE INTO crm_users(id,username,display_name,role,status,session_version,created_at)
                   VALUES('usr_iris','iris','Iris Sun','sales','active',1,?)""",
                (stamp,),
            )
            # Seed 2 research_only customers in v3_commercial_review: one owned by Alex, one by Iris
            for idx, (pid, cid, owner, dom, mail, cname) in enumerate([
                ("PRO-HTTP-A", "CUS-HTTP-A", "usr_alex", "alexbuyer.it", "info@alexbuyer.it", "Alex Buyer SRL"),
                ("PRO-HTTP-I", "CUS-HTTP-I", "usr_iris", "irisbuyer.de", "info@irisbuyer.de", "Iris Buyer GmbH"),
            ]):
                conn.execute(
                    """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,notes,created_at,updated_at)
                       VALUES(?,?,'意大利',?,'待背调',?,'Prospect Discovery',?,'Prospect Discovery 官网类别证据入库（继续背调）；',?,?)""",
                    (cid, cname, dom, owner, pid, stamp, stamp),
                )
                conn.execute(
                    """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
                       country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
                       VALUES(?,?,?,'Italy','Italy','confirmed',?,?,'target_buyer','promoted_to_crm',?,?,?)""",
                    (pid, cname, cname.lower(), f"https://{dom}", dom, cid, stamp, stamp),
                )
                quote = f"{cname} manufactures polymer masterbatch and compounds."
                conn.execute(
                    "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at) VALUES(?,?,'website_page',?,?,0.9,'website_research',?)",
                    (f"PEV-H-{idx}-1", pid, f"https://{dom}/products", quote, stamp),
                )
                verdict = {"decision": "relevant_buyer", "auto_relevant": True, "evidence_refs": [{"source_url": f"https://{dom}/products", "excerpt": quote}]}
                conn.execute(
                    "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at) VALUES(?,?,'provider_triage',?,?,0.9,'agent_provider_triage_v1',?)",
                    (f"PEV-H-{idx}-2", pid, f"https://{dom}/products", json.dumps(verdict), stamp),
                )
                conn.execute(
                    """INSERT INTO prospect_contacts(id,candidate_id,role_type,email,is_gateway,source_type,source_url,source_text,
                       confidence,verification_status,is_primary,created_at,updated_at)
                       VALUES(?,?,'general',?,1,'company_contact_page',?,?,0.85,'accepted',1,?,?)""",
                    (f"PCO-H-{idx}", pid, mail, f"https://{dom}/contact", f"Contact {mail}", stamp, stamp),
                )
                conn.execute(
                    """INSERT INTO contacts(id,customer_id,role_class,email,verify_result,email_mx,verified_at,is_do_not_send,source,notes)
                       VALUES(?,?,'general',?,'通过',1,?,0,'Prospect Discovery / company_contact_page',?)""",
                    (f"CON-H-{idx}", cid, mail, stamp, f"Prospect {pid} / contact PCO-H-{idx}"),
                )
                conn.execute(
                    "INSERT INTO crm_prospect_research_snapshots(customer_id,candidate_id,version,snapshot_json,snapshot_hash,evidence_count,captured_at) VALUES(?,?,?,?,?,?,?)",
                    (cid, pid, "v1", json.dumps({"product_admission_v3": {"research_only": True}}), f"hash-{idx}", 2, stamp),
                )
                conn.execute(
                    "INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,queries_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (cid, "v1", "done_no_buyer", 1, json.dumps([{"category": "ai_live_public_source", "status": "completed"}]), stamp, stamp),
                )
                conn.execute(
                    """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,created_at,updated_at)
                       VALUES(?,?,'商业审核',?,'action','A','open',0,?,?,1,?,?)""",
                    (f"TSK-H-{idx}", cid, stamp[:10], POST.TYPE, POST.COMMERCIAL_REVIEW, stamp, stamp),
                )
            conn.commit()
            conn.close()

            env = {
                "CRM_ACTIVE_COMPANY": "LANJING",
                "CRM_DB": str(db_path),
                "CRM_DB_ENGINE": "sqlite",
                "CRM_MULTI_USER_AUTH": "0",
                "CRM_GATEWAY_SESSION_SECRET": secret,
                "CRM_PROSPECT_PROCUREMENT_FIRST_V3": "1",
                "CRM_PROSPECT_POST_PROMOTION_V3": "1",
            }
            old_db_path = db.DB_PATH
            old_app_db_path = APP_MOD.DB_PATH
            SALES_AUTH.shared_secret.cache_clear()
            try:
                with mock.patch.dict(os.environ, env, clear=False):
                    db.DB_PATH = str(db_path)
                    APP_MOD.DB_PATH = str(db_path)
                    with mock.patch.object(COMPANY_SCOPE, "selected_db", return_value=db_path):
                        client = TestClient(APP_MOD.app)

                        # 1) Anonymous -> 401 (NEVER defaults to Alex!)
                        r_anon_get = client.get("/api/daily-acquisition/research-only/pending-review")
                        self.assertEqual(r_anon_get.status_code, 401)
                        r_anon_post = client.post("/api/daily-acquisition/research-only/CUS-HTTP-A/commercial-release", json={"note": "anon attempt"})
                        self.assertEqual(r_anon_post.status_code, 401)

                        # 2) Sales employee Iris sees ONLY Iris's customer, NOT Alex's
                        path_get = "/api/daily-acquisition/research-only/pending-review"
                        h_iris_get = SALES_AUTH.make_headers("GET", path_get, b"", "usr_iris", secret)
                        r_iris_get = client.get(path_get, headers=h_iris_get)
                        self.assertEqual(r_iris_get.status_code, 200, r_iris_get.text)
                        self.assertEqual([x["customer_id"] for x in r_iris_get.json()["items"]], ["CUS-HTTP-I"])

                        # 3) Sales employee Iris attempting to release Alex's customer -> 403!
                        path_rel_a = "/api/daily-acquisition/research-only/CUS-HTTP-A/commercial-release"
                        body_rel = json.dumps({"note": "越权尝试放行"}).encode("utf-8")
                        h_iris_forbid = SALES_AUTH.make_headers("POST", path_rel_a, body_rel, "usr_iris", secret)
                        h_iris_forbid["content-type"] = "application/json"
                        r_iris_forbid = client.post(path_rel_a, content=body_rel, headers=h_iris_forbid)
                        self.assertEqual(r_iris_forbid.status_code, 403, r_iris_forbid.text)

                        # 4) Sales employee Iris releasing Iris's OWN customer -> 200!
                        path_rel_i = "/api/daily-acquisition/research-only/CUS-HTTP-I/commercial-release"
                        body_ok = json.dumps({"note": "Iris 确认德企客户商业适配并放行待审批草稿"}).encode("utf-8")
                        h_iris_ok = SALES_AUTH.make_headers("POST", path_rel_i, body_ok, "usr_iris", secret)
                        h_iris_ok["content-type"] = "application/json"
                        r_iris_ok = client.post(path_rel_i, content=body_ok, headers=h_iris_ok)
                        self.assertEqual(r_iris_ok.status_code, 200, r_iris_ok.text)
                        self.assertTrue(r_iris_ok.json()["converted_to_first_touch"])
                        self.assertEqual(r_iris_ok.json()["released_by"], "usr_iris")

                        # 5) Admin Alex sees remaining pending items and can release -> 200!
                        h_alex_get = SALES_AUTH.make_headers("GET", path_get, b"", "usr_alex", secret)
                        r_alex_get = client.get(path_get, headers=h_alex_get)
                        self.assertEqual(r_alex_get.status_code, 200)
                        self.assertEqual([x["customer_id"] for x in r_alex_get.json()["items"]], ["CUS-HTTP-A"])

                        body_admin = json.dumps({"note": "管理员 Alex 确认意企客户商业放行"}).encode("utf-8")
                        h_alex_post = SALES_AUTH.make_headers("POST", path_rel_a, body_admin, "usr_alex", secret)
                        h_alex_post["content-type"] = "application/json"
                        r_alex_post = client.post(path_rel_a, content=body_admin, headers=h_alex_post)
                        self.assertEqual(r_alex_post.status_code, 200, r_alex_post.text)
                        self.assertTrue(r_alex_post.json()["converted_to_first_touch"])
            finally:
                db.DB_PATH = old_db_path
                APP_MOD.DB_PATH = old_app_db_path
                SALES_AUTH.shared_secret.cache_clear()

    # ------------------------------------------------------------------
    # Real isolated PG17 end-to-end verification:
    # research_only_admission FULL LIFECYCLE + P0-E + R2/R4/R5 + official roles
    # ------------------------------------------------------------------
    @unittest.skipIf(PG17_BIN is None, "Local PG17 binaries not available")
    def test_real_pg17_research_only_full_lifecycle_and_continuity(self):
        from database_runtime_factory import close_pg_pools, open_pg_connection
        import multi_sales_identity as MSI
        import postgres_isolated_rehearsal as PG_CLUSTER
        from postgres_schema_installer import install_schema, provision_three_roles

        with PG_CLUSTER.cluster(PG17_BIN) as root:
            with closing(PG_CLUSTER.PG.connect(root)) as admin:
                with admin.transaction():
                    admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                    passwords = provision_three_roles(admin)
                    admin.execute("GRANT CREATE ON DATABASE postgres TO crm_migrator")

            schema_name = "crm_conv_opt_v1_test"
            base_env = {
                "CRM_DB_ENGINE": "postgresql",
                "CRM_PG_HOST": str(root / "socket"),
                "CRM_PG_PORT": str(PG_CLUSTER.PG.PORT),
                "CRM_PG_DATABASE": "postgres",
                "CRM_PG_SCHEMA": schema_name,
                "CRM_PROSPECT_CATEGORY_RESEARCH_V2": "1",
                "CRM_PROSPECT_PROCUREMENT_FIRST_V3": "1",
                "CRM_PROSPECT_POST_PROMOTION_V3": "1",
                "CRM_PROSPECT_AI_RESEARCH_V2": "0",
            }
            migrator_env = {
                **base_env,
                "CRM_PG_USER": "crm_migrator",
                "CRM_PG_PASSWORD": passwords["crm_migrator"],
            }
            with mock.patch.dict(os.environ, migrator_env):
                m_conn = open_pg_connection()
                try:
                    with DB_ACCESS.begin_write(m_conn):
                        install_schema(
                            m_conn, schema=schema_name,
                            owner_role="crm_migrator", app_role="crm_app",
                            readonly_role="crm_readonly", apply_three_roles=True,
                        )
                    m_conn._pg_conn.commit()
                finally:
                    m_conn.close()
                    close_pg_pools()

            with tempfile.TemporaryDirectory() as tmpdir:
                fake_db = Path(tmpdir) / "lanjing_crm.db"
                fake_db.write_text("", encoding="utf-8")
                app_env = {
                    **base_env,
                    "CRM_DB": str(fake_db),
                    "CRM_PG_USER": "crm_app",
                    "CRM_PG_PASSWORD": passwords["crm_app"],
                }
                with mock.patch.dict(os.environ, app_env):
                    old_path = db.DB_PATH
                    db.DB_PATH = str(fake_db)
                    try:
                        conn = open_pg_connection()
                        try:
                            MSI.seed_bootstrap(conn)
                            stamp = db.now_str()
                            # Seed a category-only Italian manufacturer (mirroring PRO-1045 / PRO-1046)
                            conn.execute(
                                """INSERT INTO prospect_candidates(
                                    id,company_name,normalized_name,country,target_country,
                                    country_validation_status,website,domain,company_type,buyer_fit,
                                    review_priority,review_tier,discovery_status,total_score,
                                    email,created_at,updated_at
                                ) VALUES(
                                    'PRO-PG-1046','BREVI-PLAST SRL','brevi-plast srl','Italy','Italy',
                                    'confirmed','https://breviplast.it','breviplast.it','compounder','target_buyer',
                                    62,'medium','discovered',25,'info@breviplast.it',?,?
                                )""",
                                (stamp, stamp),
                            )
                            quote = "Specialisti nella distribuzione di polimeri e produzione di masterbatch."
                            conn.execute(
                                """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at)
                                   VALUES('PEV-PG-1','PRO-PG-1046','website_page','https://breviplast.it/prodotti',?,0.9,'website_research',?)""",
                                (quote, stamp),
                            )
                            verdict = {"decision": "relevant_buyer", "auto_relevant": True, "evidence_refs": [{"source_url": "https://breviplast.it/prodotti", "excerpt": quote}]}
                            conn.execute(
                                """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at)
                                   VALUES('PEV-PG-2','PRO-PG-1046','provider_triage','https://breviplast.it/prodotti',?,0.9,'agent_provider_triage_v1',?)""",
                                (json.dumps(verdict, ensure_ascii=False), stamp),
                            )
                            conn.execute(
                                """INSERT INTO prospect_contacts(
                                    id,candidate_id,role_type,email,is_gateway,source_type,source_url,source_text,
                                    confidence,verification_status,is_primary,created_at,updated_at
                                ) VALUES(
                                    'PCO-PG-1','PRO-PG-1046','general','info@breviplast.it',1,'company_contact_page',
                                    'https://breviplast.it/contatti','Contatti info@breviplast.it',0.85,'accepted',1,?,?
                                )""",
                                (stamp, stamp),
                            )
                            conn.commit()

                            # 1) Verify _promotable_ids finds PRO-PG-1046 under V2=1
                            prom_ids = DAC._promotable_ids(conn, 10)
                            self.assertIn("PRO-PG-1046", prom_ids)

                            # 2) Promote under V2=1 -> research_only_admission=True, 0 outbox!
                            prom = PPS.promote_candidate(conn, "PRO-PG-1046", actor="daily_acquisition")
                            conn.commit()
                            cid = prom["customer_id"]
                            self.assertTrue(prom["research_only_admission"])
                            self.assertFalse(prom["outbound_authorized"])
                            self.assertTrue(PRODUCT.research_only_admission(conn, cid))
                            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)
                            # Duplicate promotion MUST be idempotent (no second customer created!)
                            dup = PPS.promote_candidate(conn, "PRO-PG-1046", actor="daily_acquisition")
                            conn.commit()
                            self.assertTrue(dup.get("idempotent"))
                            self.assertFalse(dup.get("created"))
                            self.assertEqual(dup["customer_id"], cid)
                            self.assertEqual(conn.execute("SELECT count(*) FROM customers").fetchone()[0], 1)

                            # 3) Verify initial task is in v3_procurement_wait and first_touch is blocked
                            t0 = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (prom["task_id"],)).fetchone())
                            self.assertEqual(t0["task_type"], POST.TYPE)
                            self.assertEqual(t0["processing_state"], POST.WAIT)
                            self.assertFalse(FT.state(conn, cid)["eligible"])
                            self.assertEqual(FT.state(conn, cid)["state"], "research_or_human_review_required")

                            # 4) Simulate procurement research completion + verified buyer contact
                            conn.execute(
                                """UPDATE crm_procurement_research
                                   SET status='done_no_buyer', queries_json=?, updated_at=?
                                   WHERE customer_id=?""",
                                (json.dumps([{"category": "ai_live_public_source", "status": "completed"}]), stamp, cid),
                            )
                            conn.execute(
                                """UPDATE contacts
                                   SET verify_result='通过', email_mx=1, verified_at=?, verify_note='MX verified'
                                   WHERE customer_id=? AND email='info@breviplast.it'""",
                                (stamp, cid),
                            )
                            conn.commit()
                            self.assertTrue(STAGE.assessment(conn, cid)["ready"])

                            # 5) Reconcile routes research_only customer to v3_commercial_review
                            #    (NOT bypassing into automatic first_touch!)
                            rec = POST.reconcile(conn, limit=10)
                            conn.commit()
                            self.assertEqual(rec["counts"].get("routed_to_commercial_review"), 1)
                            t1 = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (prom["task_id"],)).fetchone())
                            self.assertEqual(t1["processing_state"], POST.COMMERCIAL_REVIEW)
                            self.assertEqual(t1["kind"], "action")
                            self.assertEqual(t1["is_send"], 0)
                            self.assertEqual(t1["requires_approval"], 1)
                            # Still strictly blocked from automatic first_touch & 0 outbox!
                            self.assertTrue(PRODUCT.research_only_admission(conn, cid))
                            self.assertFalse(FT.state(conn, cid)["eligible"])
                            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)

                            # Pending commercial review queue exposes it clearly
                            pending = POST.pending_commercial_reviews(conn)
                            self.assertEqual([x["customer_id"] for x in pending], [cid])
                            self.assertFalse(pending[0]["auto_send"])

                            # 6) Non-human actor CANNOT release commercial review (fail-closed!)
                            with self.assertRaises(ValueError):
                                POST.release_research_only_commercial_review(
                                    conn, cid, actor_user_id="daily_acquisition", note="trying auto release"
                                )

                            # 6b) Atomic rollback check: if task conversion fails (no open research task),
                            #     release MUST raise and leave research_only_admission=True!
                            conn.execute("UPDATE tasks SET status='closed' WHERE id=?", (prom["task_id"],))
                            conn.commit()
                            with self.assertRaises(ValueError):
                                POST.release_research_only_commercial_review(
                                    conn, cid, actor_user_id="usr_alex", actor_role="admin", note="无待转任务时必须拒绝并回滚"
                                )
                            conn.rollback()
                            self.assertTrue(PRODUCT.research_only_admission(conn, cid))
                            conn.execute("UPDATE tasks SET status='open' WHERE id=?", (prom["task_id"],))
                            conn.commit()

                            # 7) Real PG17 concurrency test:
                            #    2 human release requests + 1 background POST.reconcile() worker racing concurrently!
                            barrier = threading.Barrier(3)
                            release_outcomes = []
                            reconcile_outcomes = []

                            def _worker_release(idx: int):
                                c_thr = open_pg_connection()
                                try:
                                    barrier.wait(timeout=5)
                                    c_thr.execute("BEGIN IMMEDIATE")
                                    out = POST.release_research_only_commercial_review(
                                        c_thr, cid, actor_user_id="usr_alex", actor_role="admin",
                                        note=f"并发测试人工确认放行 #{idx}",
                                    )
                                    c_thr.commit()
                                    release_outcomes.append(("ok", out))
                                except Exception as exc:
                                    c_thr.rollback()
                                    release_outcomes.append(("err", str(exc)))
                                finally:
                                    c_thr.close()

                            def _worker_reconcile():
                                c_thr = open_pg_connection()
                                try:
                                    barrier.wait(timeout=5)
                                    out = POST.reconcile(c_thr, limit=10)
                                    c_thr.commit()
                                    reconcile_outcomes.append(("ok", out))
                                except Exception as exc:
                                    c_thr.rollback()
                                    reconcile_outcomes.append(("err", str(exc)))
                                finally:
                                    c_thr.close()

                            threads = [
                                threading.Thread(target=_worker_release, args=(1,)),
                                threading.Thread(target=_worker_release, args=(2,)),
                                threading.Thread(target=_worker_reconcile),
                            ]
                            for th in threads:
                                th.start()
                            for th in threads:
                                th.join(timeout=15)

                            ok_rels = [x for x in release_outcomes if x[0] == "ok"]
                            err_rels = [x for x in release_outcomes if x[0] == "err"]
                            self.assertEqual(len(ok_rels), 1, f"Expected exactly 1 concurrent release win, got {release_outcomes}")
                            self.assertEqual(len(err_rels), 1, f"Expected exactly 1 concurrent release reject, got {release_outcomes}")
                            self.assertEqual(len(reconcile_outcomes), 1)
                            self.assertEqual(reconcile_outcomes[0][0], "ok", reconcile_outcomes)

                            rel = ok_rels[0][1]
                            self.assertTrue(rel["ok"])
                            self.assertTrue(rel["converted_to_first_touch"])
                            self.assertFalse(rel["research_only_admission"])
                            self.assertFalse(rel["auto_approved"])
                            self.assertFalse(rel["auto_sent"])
                            self.assertFalse(PRODUCT.research_only_admission(conn, cid))
                            # Exactly 1 change_log release audit row
                            cl_cnt = conn.execute(
                                "SELECT count(*) FROM change_log WHERE entity='customers' AND entity_id=? AND field='research_only_commercial_release'",
                                (cid,),
                            ).fetchone()[0]
                            self.assertEqual(cl_cnt, 1)

                            # Task is now approval-only first_touch, ready for draft prep, STILL 0 auto-sent!
                            t2 = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (prom["task_id"],)).fetchone())
                            self.assertEqual(t2["task_type"], "first_touch")
                            self.assertEqual(t2["requires_approval"], 1)
                            st_after = FT.state(conn, cid)
                            self.assertTrue(st_after["eligible"], st_after)
                            self.assertEqual(st_after["state"], "task_ready")
                            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)
                        finally:
                            conn.close()
                            close_pg_pools()
                    finally:
                        db.DB_PATH = old_path

    # ------------------------------------------------------------------
    # Item 2: Multilingual B2B finder eligibility + QEV-enriched source_proof
    # ------------------------------------------------------------------
    def test_item2_multilingual_b2b_finder_and_qev_enriched_source_proof(self):
        import procurement_b2b_email_finder_service as B2B
        import prospect_procurement_first_v3 as PF
        import quickemailverification_service as QEV

        QEV.ensure_schema(self.conn)
        stamp = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,priority,status,owner_user_id,source_primary,source_ref,created_at,updated_at)
               VALUES('CUS-MDE','Nemitz GmbH','德国','nemitzgmbh.de','B','待背调','usr_alex','Prospect Discovery','PRO-MDE',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,priority,status,owner_user_id,source_primary,created_at,updated_at)
               VALUES('CUS-OLD','Old Euro GmbH','德国','oldeuro.de','A','待开发','usr_alex','展会名单',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-MDE','Nemitz GmbH','nemitz gmbh','Germany','Germany','confirmed','https://nemitzgmbh.de','nemitzgmbh.de','target_buyer','promoted_to_crm','CUS-MDE',?,?)""",
            (stamp, stamp),
        )
        # Valid German MD (Geschäftsführung) under role_class='商务'
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,notes)
               VALUES('CON-MDE-1','CUS-MDE','Markus Schöppner','Geschäftsführung','商务',NULL,0,
                      'External Agent API:public_procurement_research:https://nemitzgmbh.de/impressum/',
                      '来源：https://nemitzgmbh.de/impressum/')""",
        )
        # Sales title (Vertrieb) and website publisher (Directeur de publication) MUST be rejected
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,notes)
               VALUES('CON-MDE-SALES','CUS-MDE','Hans Sales','Vertriebsleiter','商务',NULL,0,
                      'External Agent API:public_procurement_research:https://nemitzgmbh.de/team/',
                      '来源：https://nemitzgmbh.de/team/')""",
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,notes)
               VALUES('CON-MDE-PUB','CUS-MDE','Jean Editor','Directeur de publication','商务',NULL,0,
                      'External Agent API:public_procurement_research:https://nemitzgmbh.de/legal/',
                      '来源：https://nemitzgmbh.de/legal/')""",
        )
        # Older non-prospect German customer with English CEO
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,is_do_not_send,source,notes)
               VALUES('CON-OLD-1','CUS-OLD','Klaus Weber','Managing Director','管理层',NULL,0,
                      'External Agent API:public_procurement_research:https://oldeuro.de/about/',
                      '来源：https://oldeuro.de/about/')""",
        )
        self.conn.commit()

        targets = B2B.find_eligible_targets(self.conn, limit=10)
        cids = [t["contact_id"] for t in targets]
        self.assertIn("CON-MDE-1", cids)
        self.assertNotIn("CON-MDE-SALES", cids)
        self.assertNotIn("CON-MDE-PUB", cids)
        # Fresh promoted prospect ranks ahead of older non-prospect customer in same eu_focus market
        self.assertEqual(cids[0], "CON-MDE-1")
        self.assertEqual(targets[0]["role_class"], "管理层")
        self.assertTrue(targets[0]["fresh_prospect"])

        # Now test QEV-verified enrichment source_proof in prospect_procurement_first_v3
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,email_mx,verify_result,verified_at,verify_note,is_do_not_send,source,notes)
               VALUES('CON-MDE-QEV','CUS-MDE','Peter Nemitz','Purchasing Manager','采购','peter.nemitz@nemitzgmbh.de','personal',1,'通过',?,
                      'B2B邮箱查寻(hunter) + QEV实测通过',0,'External Agent API:public_procurement_research:https://nemitzgmbh.de/impressum/',
                      '【B2B邮箱查寻】经 hunter 查得 peter.nemitz@nemitzgmbh.de，QEV 实测通过')""",
            (stamp,),
        )
        self.conn.commit()
        p = dict(self.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-MDE'").fetchone())
        ct = dict(self.conn.execute("SELECT * FROM contacts WHERE id='CON-MDE-QEV'").fetchone())

        # Without QEV table row, must fail closed
        self.assertFalse(PF.source_proof(self.conn, p, ct))

        # With accept_all=1 QEV row, must still fail closed
        self.conn.execute(
            """INSERT INTO crm_qev_verifications(email,status,verdict,accept_all,disposable,safe_to_send,checked_at,updated_at)
               VALUES('peter.nemitz@nemitzgmbh.de','verified','valid',1,0,1,?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()
        self.assertFalse(PF.source_proof(self.conn, p, ct))

        # With strict valid + accept_all=0 + disposable=0 + safe_to_send=1, passes source_proof!
        self.conn.execute(
            "UPDATE crm_qev_verifications SET accept_all=0 WHERE email='peter.nemitz@nemitzgmbh.de'"
        )
        self.conn.commit()
        self.assertTrue(PF.source_proof(self.conn, p, ct))
        with mock.patch.dict(os.environ, {"CRM_PROSPECT_PROCUREMENT_FIRST_V3": "1"}):
            a = PF.assessment(self.conn, "CUS-MDE")
            self.assertEqual(a["state"], "buyer_route_ready")
            self.assertEqual(a["selected_contact_id"], "CON-MDE-QEV")

    # ------------------------------------------------------------------
    # Item 3a: Truncated prospect_contacts.source_text falls back to
    #          stored same-domain website_page in prospect_evidence
    # ------------------------------------------------------------------
    def test_item3a_truncated_official_contact_uses_stored_website_page(self):
        import prospect_procurement_first_v3 as PF

        stamp = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,created_at,updated_at)
               VALUES('CUS-ACME','Acme Plastic','意大利','acmeplastic.it','待背调','usr_alex','Prospect Discovery','PRO-ACME',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-ACME','Acme Plastic','acme plastic','Italy','Italy','confirmed','https://acmeplastic.it','acmeplastic.it','target_buyer','promoted_to_crm','CUS-ACME',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(id,candidate_id,role_type,email,is_gateway,source_type,source_url,source_text,
               confidence,verification_status,is_primary,created_at,updated_at)
               VALUES('PCO-ACME','PRO-ACME','general','info@acmeplastic.it',1,'company_homepage','https://acmeplastic.it/',
                      'Acme Plastic - Polimeri e Masterbatch Menu Home Chi siamo',0.7,'accepted',1,?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,role_class,email,verify_result,email_mx,verified_at,is_do_not_send,source,notes)
               VALUES('CON-ACME','CUS-ACME','general','info@acmeplastic.it','通过',1,?,0,'Prospect Discovery / company_homepage','Prospect PRO-ACME')""",
            (stamp,),
        )
        self.conn.commit()
        p = dict(self.conn.execute("SELECT * FROM prospect_candidates WHERE id='PRO-ACME'").fetchone())
        ct = dict(self.conn.execute("SELECT * FROM contacts WHERE id='CON-ACME'").fetchone())

        # Without stored website_page containing the literal email -> False
        self.assertFalse(PF.official_prospect_contact(self.conn, p, ct))

        # Foreign-domain website_page -> still False
        self.conn.execute(
            "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,created_at) VALUES('PEV-FOREIGN','PRO-ACME','website_page','https://otherdir.com/acme','Contact info@acmeplastic.it',0.8,?)",
            (stamp,),
        )
        self.conn.commit()
        self.assertFalse(PF.official_prospect_contact(self.conn, p, ct))

        # Same-domain website_page containing literal email -> True!
        self.conn.execute(
            "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,created_at) VALUES('PEV-OWN','PRO-ACME','website_page','https://acmeplastic.it/','Footer: info@acmeplastic.it P.IVA 01872930357',0.8,?)",
            (stamp,),
        )
        self.conn.commit()
        self.assertTrue(PF.official_prospect_contact(self.conn, p, ct))
        self.assertTrue(PF.source_proof(self.conn, p, ct))

    # ------------------------------------------------------------------
    # Item 3b: Statutory legal_entity country signal + conflict & hard-exclusion guards
    # ------------------------------------------------------------------
    def test_item3b_country_legal_entity_signal_and_hard_exclusions(self):
        import prospect_discovery_service as PDS

        # Germany: phone + GmbH -> confirmed
        res_de = PDS.validate_candidate_country(
            "Germany", "constab.com",
            {"combined_text": "CONSTAB Polyolefin Additives GmbH, Handelsregister HRB 1234", "phones": ["+49 2952 8190"]},
        )
        self.assertEqual(res_de["status"], "confirmed")
        self.assertIn("legal_entity", {s["kind"] for s in res_de["signals"] if s["country"] == "Germany"})

        # South Korea: .kr + 사업자등록번호 -> confirmed
        res_kr = PDS.validate_candidate_country(
            "South Korea", "samhwaci.co.kr",
            {"combined_text": "주식회사 삼화씨아이 사업자등록번호 123-45-67890", "phones": []},
        )
        self.assertEqual(res_kr["status"], "confirmed")

        # US: text + State ZIP -> confirmed
        res_us = PDS.validate_candidate_country(
            "United States", "otechcompounds.com",
            {"combined_text": "OTECH Compounds United States, 123 Polymer Way, Houston, TX 77001", "phones": []},
        )
        self.assertEqual(res_us["status"], "confirmed")

        # Multinational with both Italy (italia+S.r.l.) and Germany (deutschland+GmbH), no .it/+39 -> stays likely
        res_multi = PDS.validate_candidate_country(
            "Italy", "gabriel-chemie.com",
            {"combined_text": "Gabriel-Chemie Italia S.r.l. Milano and Gabriel-Chemie Deutschland GmbH", "phones": []},
        )
        self.assertEqual(res_multi["status"], "likely")

        # Foreign ccTLD (.cn) overrides US text + ZIP -> mismatch China!
        res_cn = PDS.validate_candidate_country(
            "United States", "fakeus.cn",
            {"combined_text": "Export to USA, Houston, TX 77001", "phones": []},
        )
        self.assertEqual(res_cn["status"], "mismatch")
        self.assertEqual(res_cn["country"], "China")

        # Hard-excluded Russia/Iran remain strictly blocked
        res_ru = PDS.validate_candidate_country(
            "Germany", "polyru.com",
            {"combined_text": "Москва Россия ОГРН 1027700132195", "phones": ["+7 495 1234567"]},
        )
        excl = PDS.detect_hard_excluded_country(res_ru)
        self.assertTrue(excl["blocked"])
        self.assertEqual(excl["country"], "Russia")

    # ------------------------------------------------------------------
    # Item 4: Mail-hub outage decoupled read-only acquisition (fail-closed)
    # ------------------------------------------------------------------
    def test_item4_mail_decoupled_acquisition_fail_closed_and_isolated(self):
        import datetime as dt
        import daily_acquisition_controller as DAC
        import prospect_mail_decoupled_acquisition as MDA

        MDA.reset_cooldown_for_tests()
        now = dt.datetime(2026, 12, 8, 18, 30, 0)
        t1 = (now - dt.timedelta(minutes=12)).strftime("%Y-%m-%d %H:%M:%S")
        t2 = (now - dt.timedelta(minutes=4)).strftime("%Y-%m-%d %H:%M:%S")

        # 1) Healthy orchestrator -> must NOT trigger
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(id,mode,status,started_at,finished_at,completed_steps,stopped_after,error,created_at,updated_at)
               VALUES('ORC-OK-1','execute','completed',?,?,12,NULL,NULL,?,?)""",
            (t1, t1, t1, t1),
        )
        self.conn.execute(
            """INSERT INTO worker_orchestrator_runs(id,mode,status,started_at,finished_at,completed_steps,stopped_after,error,created_at,updated_at)
               VALUES('ORC-OK-2','execute','completed',?,?,12,NULL,NULL,?,?)""",
            (t2, t2, t2, t2),
        )
        self.conn.commit()
        with mock.patch("company_runtime_scope.active_company", return_value="LANJING"), \
             mock.patch("crm_runtime_control.automation_enabled", return_value=True), \
             mock.patch("release_drain.holding", return_value=False):
            out_healthy = MDA.maybe_run(self.conn, now=now)
            self.assertFalse(out_healthy["triggered"])

            # 2) Non-mail failure (process_restart_recovery) -> must NOT trigger
            self.conn.execute("DELETE FROM worker_orchestrator_runs")
            for idx, ts in enumerate((t1, t2), start=1):
                self.conn.execute(
                    """INSERT INTO worker_orchestrator_runs(id,mode,status,started_at,finished_at,completed_steps,stopped_after,error,created_at,updated_at)
                       VALUES(?,'execute','failed',?,?,6,'process_restart_recovery','restarted',?,?)""",
                    (f"ORC-RST-{idx}", ts, ts, ts, ts),
                )
            self.conn.commit()
            out_rst = MDA.maybe_run(self.conn, now=now)
            self.assertFalse(out_rst["triggered"])
            self.assertIn("non_mail_failure_step", str(out_rst.get("reason") or ""))

            # 3) Consecutive recent inbound_sync failures -> triggers isolated_evidence_only=True!
            self.conn.execute("DELETE FROM worker_orchestrator_runs")
            for idx, ts in enumerate((t1, t2), start=1):
                self.conn.execute(
                    """INSERT INTO worker_orchestrator_runs(id,mode,status,started_at,finished_at,completed_steps,stopped_after,error,created_at,updated_at)
                       VALUES(?,'execute','failed',?,?,1,'inbound_sync','503 mail hub unavailable',?,?)""",
                    (f"ORC-MAIL-{idx}", ts, ts, ts, ts),
                )
            self.conn.commit()

            calls = []
            def _fake_runner(**kwargs):
                calls.append(kwargs)
                return {"ok": True, "action": "research", "selected": 2, "creates_outbound_drafts": False}

            out_trig = MDA.maybe_run(self.conn, now=now, runner=_fake_runner)
            self.assertTrue(out_trig["triggered"])
            self.assertTrue(out_trig["isolated_evidence_only"])
            self.assertFalse(out_trig["outbound_created"])
            self.assertFalse(out_trig["approved"])
            self.assertFalse(out_trig["scheduled"])
            self.assertFalse(out_trig["sent"])
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0]["isolated_evidence_only"])

            # Immediate second call within 600s cooldown -> skipped!
            out_cool = MDA.maybe_run(self.conn, now=now + dt.timedelta(seconds=60), runner=_fake_runner)
            self.assertFalse(out_cool["triggered"])
            self.assertEqual(out_cool["reason"], "cooldown_active")
            self.assertEqual(len(calls), 1)

        # 4) Verify DAC.run_once(isolated_evidence_only=True) blocks first_touch_draft & promotion
        fake_snap = {
            "policy": {"daily_research_hard_cap": 150, "max_discovery_backlog": 30},
            "metrics": {"researched": 150, "research_budget_consumed": 150},
            "research_budget_continuity": {"released_remaining_slots": 0, "remaining_slots": 0},
            "deficits": {"discovered": 0, "researched": 0, "promoted": 5},
            "inventory": {"research_backlog": 10, "discovery_backlog": 30, "promotable_backlog": 20, "first_touch_executable_backlog": 5},
            "decision": {"mode": "active", "lane": "first_touch_draft"},
        }
        with mock.patch.object(DAC, "_refresh_daily_run", return_value={"preview": fake_snap, "run": {"id": "ACQ-TEST"}}), \
             mock.patch.object(DAC, "_supply_recovery_overlay", return_value=(None, {"recommended_lane": "none"})), \
             mock.patch.object(DAC, "_effective_supply_lane", return_value={"selected_lane": "first_touch_draft", "applied": False}), \
             mock.patch.object(DAC, "_finish_no_work", return_value=(fake_snap, {"id": "ACQ-TEST"})):
            iso_res = DAC.run_once(limit=3, isolated_evidence_only=True)
            self.assertTrue(iso_res["isolated_evidence_only"])
            self.assertEqual(iso_res["action"], "isolated_mail_outage_no_readonly_work")
            self.assertFalse(iso_res.get("creates_outbound_drafts"))
            self.assertEqual(iso_res["selected"], 0)

    # ------------------------------------------------------------------
    # Google Decision 1 autonomous commercial review (approve / reject / hold)
    # ------------------------------------------------------------------
    def test_google_decision_autonomous_commercial_review_release_reject_and_hold(self):
        import gemini_decision_engine as GDEC
        import prospect_post_promotion_v3 as POST
        import prospect_product_readiness_v3 as PRODUCT

        # 1) Verify calibrated threshold math inside GDEC.adjudicate_commercial_release()
        with mock.patch.object(
            GDEC,
            "evaluate",
            return_value={
                "answers": {
                    "commercial_action": {"choice": "approve_first_touch_draft", "confidence": 0.91},
                    "is_genuine_additive_buyer": {"noul": 0.89},
                    "fit_and_contact_quality": {"score": 2.6},
                    "is_competitor_or_irrelevant_reseller": {"noul": 0.05},
                },
                "_latency_ms": 180,
            },
        ):
            v_ok = GDEC.adjudicate_commercial_release(
                "Acme Plastic", "acmeplastic.it", "Italy", "Polimeri e Masterbatch", "info@"
            )
            self.assertEqual(v_ok["decision"], "approve_first_touch_draft")

        # Borderline competitor probability (>0.18) must fail-closed to hold
        with mock.patch.object(
            GDEC,
            "evaluate",
            return_value={
                "answers": {
                    "commercial_action": {"choice": "approve_first_touch_draft", "confidence": 0.85},
                    "is_genuine_additive_buyer": {"noul": 0.82},
                    "fit_and_contact_quality": {"score": 2.2},
                    "is_competitor_or_irrelevant_reseller": {"noul": 0.35},
                },
                "_latency_ms": 150,
            },
        ):
            v_border = GDEC.adjudicate_commercial_release(
                "Peer Chem", "peerchem.de", "Germany", "We make our own antioxidants", "info@"
            )
            self.assertEqual(v_border["decision"], "hold_insufficient_evidence")

        # 2) End-to-end reconcile() with 3 research_only customers: approve, reject, hold
        stamp = db.now_str()
        cases = [
            ("PRO-GD-1", "CUS-GD-1", "TSK-GD-1", "acme-gd.it", "Acme GD SRL", "info@acme-gd.it"),
            ("PRO-GD-2", "CUS-GD-2", "TSK-GD-2", "peer-gd.de", "Peer Competitor GmbH", "info@peer-gd.de"),
            ("PRO-GD-3", "CUS-GD-3", "TSK-GD-3", "ambig-gd.fr", "Ambiguous SAS", "info@ambig-gd.fr"),
        ]
        for idx, (pid, cid, tid, dom, cname, mail) in enumerate(cases, start=1):
            self.conn.execute(
                """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,notes,created_at,updated_at)
                   VALUES(?,?,'意大利',?,'待背调','usr_alex','Prospect Discovery',?,'Prospect Discovery 官网类别证据入库（继续背调）；',?,?)""",
                (cid, cname, dom, pid, stamp, stamp),
            )
            self.conn.execute(
                """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
                   country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
                   VALUES(?,?,?,'Italy','Italy','confirmed',?,?,'target_buyer','promoted_to_crm',?,?,?)""",
                (pid, cname, cname.lower(), f"https://{dom}", dom, cid, stamp, stamp),
            )
            quote = f"{cname} manufactures polymer masterbatch and compounds for packaging."
            self.conn.execute(
                "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at) VALUES(?,?,'website_page',?,?,0.9,'website_research',?)",
                (f"PEV-GD-{idx}-1", pid, f"https://{dom}/products", quote, stamp),
            )
            verdict = {"decision": "relevant_buyer", "auto_relevant": True, "evidence_refs": [{"source_url": f"https://{dom}/products", "excerpt": quote}]}
            self.conn.execute(
                "INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,provenance,created_at) VALUES(?,?,'provider_triage',?,?,0.9,'agent_provider_triage_v1',?)",
                (f"PEV-GD-{idx}-2", pid, f"https://{dom}/products", json.dumps(verdict), stamp),
            )
            self.conn.execute(
                """INSERT INTO prospect_contacts(id,candidate_id,role_type,email,is_gateway,source_type,source_url,source_text,
                   confidence,verification_status,is_primary,created_at,updated_at)
                   VALUES(?,?,'general',?,1,'company_contact_page',?,?,0.85,'accepted',1,?,?)""",
                (f"PCO-GD-{idx}", pid, mail, f"https://{dom}/contact", f"Contact {mail}", stamp, stamp),
            )
            self.conn.execute(
                """INSERT INTO contacts(id,customer_id,role_class,email,verify_result,email_mx,verified_at,is_do_not_send,source,notes)
                   VALUES(?,?,'general',?,'通过',1,?,0,'Prospect Discovery / company_contact_page',?)""",
                (f"CON-GD-{idx}", cid, mail, stamp, f"Prospect {pid} / contact PCO-GD-{idx}"),
            )
            self.conn.execute(
                "INSERT INTO crm_prospect_research_snapshots(customer_id,candidate_id,version,snapshot_json,snapshot_hash,evidence_count,captured_at) VALUES(?,?,?,?,?,?,?)",
                (cid, pid, "v1", json.dumps({"product_admission_v3": {"research_only": True}}), f"gd-hash-{idx}", 2, stamp),
            )
            self.conn.execute(
                "INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,queries_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (cid, "v1", "done_no_buyer", 1, json.dumps([{"category": "ai_live_public_source", "status": "completed"}]), stamp, stamp),
            )
            self.conn.execute(
                """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
                   VALUES('prospect_candidates',?,'discovery_status','qualified','promoted_to_crm','daily_acquisition','test',?)""",
                (pid, stamp),
            )
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,created_at,updated_at)
                   VALUES(?,?,'商业审核',?,'action','A','open',0,?,?,1,?,?)""",
                (tid, cid, stamp[:10], POST.TYPE, POST.COMMERCIAL_REVIEW, stamp, stamp),
            )
        self.conn.commit()

        decision_map = {
            "Acme GD SRL": {"model": "gemini-decision-1", "decision": "approve_first_touch_draft", "action_confidence": 0.94, "is_genuine_additive_buyer_prob": 0.92, "fit_and_contact_quality_score": 2.7, "is_competitor_or_irrelevant_reseller_prob": 0.03, "latency_ms": 120},
            "Peer Competitor GmbH": {"model": "gemini-decision-1", "decision": "reject_nonbuyer_or_competitor", "action_confidence": 0.95, "is_genuine_additive_buyer_prob": 0.08, "fit_and_contact_quality_score": 0.3, "is_competitor_or_irrelevant_reseller_prob": 0.93, "latency_ms": 110},
            "Ambiguous SAS": {"model": "gemini-decision-1", "decision": "hold_insufficient_evidence", "action_confidence": 0.62, "is_genuine_additive_buyer_prob": 0.55, "fit_and_contact_quality_score": 1.5, "is_competitor_or_irrelevant_reseller_prob": 0.25, "latency_ms": 115},
        }
        call_log = []
        def _fake_adj(**kwargs):
            call_log.append(kwargs["company_name"])
            return decision_map[kwargs["company_name"]]

        with mock.patch.dict(os.environ, {
            "CRM_PROSPECT_PROCUREMENT_FIRST_V3": "1",
            "CRM_PROSPECT_POST_PROMOTION_V3": "1",
            "CRM_PROSPECT_CATEGORY_RESEARCH_V2": "1",
            "CRM_AI_COMMERCIAL_REVIEW_AUTO_RELEASE": "1",
        }), mock.patch.object(GDEC, "available", return_value=True), \
            mock.patch.object(GDEC, "adjudicate_commercial_release", side_effect=_fake_adj):
            rec = POST.reconcile(self.conn, limit=10)
            self.assertEqual(rec["counts"].get("ai_commercial_released"), 1)
            self.assertEqual(rec["counts"].get("ai_commercial_rejected"), 1)
            self.assertEqual(rec["counts"].get("ai_commercial_held"), 1)
            self.assertFalse(rec["sent"])

            # CUS-GD-1: released to approval-only first_touch, STILL 0 outbox auto-sent!
            self.assertFalse(PRODUCT.research_only_admission(self.conn, "CUS-GD-1"))
            t1 = dict(self.conn.execute("SELECT task_type, status, requires_approval FROM tasks WHERE id='TSK-GD-1'").fetchone())
            self.assertEqual(t1["task_type"], "first_touch")
            self.assertEqual(t1["status"], "open")
            self.assertEqual(t1["requires_approval"], 1)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0], 0)

            # CUS-GD-2: closed as v3_ai_commercial_rejected
            t2 = dict(self.conn.execute("SELECT task_type, status, processing_state FROM tasks WHERE id='TSK-GD-2'").fetchone())
            self.assertEqual(t2["status"], "closed")
            self.assertEqual(t2["processing_state"], POST.AI_COMMERCIAL_REJECTED)

            # CUS-GD-3: held in v3_commercial_review with 24h cooldown -> second reconcile skips API call!
            t3 = dict(self.conn.execute("SELECT status, processing_state, next_worker_at FROM tasks WHERE id='TSK-GD-3'").fetchone())
            self.assertEqual(t3["status"], "open")
            self.assertEqual(t3["processing_state"], POST.COMMERCIAL_REVIEW)
            self.assertTrue(bool(t3["next_worker_at"]))
            prev_calls = len(call_log)
            rec2 = POST.reconcile(self.conn, limit=10)
            self.assertEqual(len(call_log), prev_calls)
            self.assertEqual(rec2["counts"].get("ai_commercial_cooldown_skip"), 1)

    # ------------------------------------------------------------------
    # Dynamic reservoir-proportional promotion quota + pacing + backpressure
    # ------------------------------------------------------------------
    def test_dynamic_reservoir_promotion_quota_pacing_and_backpressure(self):
        import datetime as dt
        from zoneinfo import ZoneInfo
        import daily_acquisition_service as DAS

        tz = ZoneInfo("Asia/Shanghai")
        policy = DAS._normalize_policy({
            "daily_promoted_target": 5,
            "daily_promoted_dynamic_enabled": True,
            "daily_promoted_floor": 5,
            "daily_promoted_reservoir_ratio": 0.15,
            "daily_promoted_hard_cap": 15,
            "daily_promoted_backpressure_in_flight_cap": 15,
            "daily_promoted_backpressure_approval_min_remaining": 3,
            "daily_promoted_pacing_end_hour": 20,
        })
        healthy_budget = {
            "remaining": {"email": 50, "total": 66},
            "accounts": [
                {"owner_user_id": "usr_alex", "remaining": {"email": 25}},
                {"owner_user_id": "usr_b", "remaining": {"email": 25}},
            ],
        }
        t_evening = dt.datetime(2026, 12, 8, 20, 30, 0, tzinfo=tz)
        t_midnight = dt.datetime(2026, 12, 8, 0, 15, 0, tzinfo=tz)
        t_midday = dt.datetime(2026, 12, 8, 10, 0, 0, tzinfo=tz)

        # 1) Small reservoir (20) -> floor 5
        p_small = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=0, promotable_backlog=20,
            budget=healthy_budget, as_of=t_evening,
        )
        self.assertEqual(p_small["effective_daily_target"], 5)
        self.assertEqual(p_small["released_target_now"], 5)
        self.assertFalse(p_small["backpressure_active"])

        # 2) Medium reservoir (50) -> ceil(50 * 0.15) = 8
        p_med = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=0, promotable_backlog=50,
            budget=healthy_budget, as_of=t_evening,
        )
        self.assertEqual(p_med["effective_daily_target"], 8)

        # 3) Current reservoir (81 left + 5 promoted today = pool 86) -> 13 (stable mid-day!)
        p_86 = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=5, promotable_backlog=81,
            budget=healthy_budget, as_of=t_evening,
        )
        self.assertEqual(p_86["pool_size"], 86)
        self.assertEqual(p_86["effective_daily_target"], 13)
        self.assertEqual(p_86["remaining_released_now"], 8)

        # 4) Large reservoir (140) -> hard cap 15
        p_big = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=0, promotable_backlog=140,
            budget=healthy_budget, as_of=t_evening,
        )
        self.assertEqual(p_big["effective_daily_target"], 15)

        # 5) Smooth hourly pacing: 00:15 releases only 2 of 13; 10:00 releases 8 of 13; 20:30 releases all 13
        p_00 = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=0, promotable_backlog=86,
            budget=healthy_budget, as_of=t_midnight,
        )
        self.assertEqual(p_00["effective_daily_target"], 13)
        self.assertEqual(p_00["released_target_now"], 2)
        p_10 = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=2, promotable_backlog=84,
            budget=healthy_budget, as_of=t_midday,
        )
        self.assertEqual(p_10["effective_daily_target"], 13)
        self.assertEqual(p_10["released_target_now"], 8)
        self.assertEqual(p_10["remaining_released_now"], 6)

        # 6) Backpressure A: approval queue near cap (<=3 remaining for all accounts) -> throttled to floor 5
        full_budget = {
            "remaining": {"email": 4, "total": 4},
            "accounts": [
                {"owner_user_id": "usr_alex", "remaining": {"email": 2}},
                {"owner_user_id": "usr_b", "remaining": {"email": 2}},
            ],
        }
        p_bp_app = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=policy, promoted_today=0, promotable_backlog=90,
            budget=full_budget, as_of=t_evening,
        )
        self.assertTrue(p_bp_app["backpressure_active"])
        self.assertEqual(p_bp_app["effective_daily_target"], 5)

        # 7) Backpressure B: high 72h in-flight newly promoted (>=15) -> throttled to floor 5
        with mock.patch.object(DAS, "_recent_in_flight_promotions", return_value=16):
            p_bp_inf = DAS.compute_dynamic_promotion_plan(
                self.conn, policy=policy, promoted_today=0, promotable_backlog=90,
                budget=healthy_budget, as_of=t_evening,
            )
            self.assertTrue(p_bp_inf["backpressure_active"])
            self.assertEqual(p_bp_inf["effective_daily_target"], 5)

        # 8) Disabled flag -> falls back to static daily_promoted_target
        static_policy = DAS._normalize_policy({"daily_promoted_target": 3, "daily_promoted_dynamic_enabled": False})
        p_off = DAS.compute_dynamic_promotion_plan(
            self.conn, policy=static_policy, promoted_today=0, promotable_backlog=100,
            budget=healthy_budget, as_of=t_evening,
        )
        self.assertFalse(p_off["enabled"])
        self.assertEqual(p_off["effective_daily_target"], 3)

    # ------------------------------------------------------------------
    # No redundant second 3-day hold (`已挂起`) on post-procurement-research
    # info@ drafts already finalized by prospect_procurement_first_v3
    # ------------------------------------------------------------------
    def test_generic_review_does_not_double_hold_v3_finalized_info_draft(self):
        import email_outbox_service as EOS
        import lanjing_generic_recipient_review as GRR

        stamp = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,country,domain,status,owner_user_id,source_primary,source_ref,created_at,updated_at)
               VALUES('CUS-DH','PCW Test GmbH','德国','pcw-test.de','待开发','usr_alex','Prospect Discovery','PRO-DH',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,
               country_validation_status,website,domain,buyer_fit,discovery_status,crm_customer_id,created_at,updated_at)
               VALUES('PRO-DH','PCW Test GmbH','pcw test gmbh','Germany','Germany','confirmed','https://pcw-test.de','pcw-test.de','target_buyer','promoted_to_crm','CUS-DH',?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(id,candidate_id,role_type,email,is_gateway,source_type,source_url,source_text,
               confidence,verification_status,is_primary,created_at,updated_at)
               VALUES('PCO-DH','PRO-DH','general','info@pcw-test.de',1,'company_homepage','https://pcw-test.de/',
                      'Contact info@pcw-test.de',0.8,'accepted',1,?,?)""",
            (stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,role_class,email,verify_result,email_mx,verified_at,is_do_not_send,source,notes)
               VALUES('CON-DH','CUS-DH','general','info@pcw-test.de','通过',1,?,0,'Prospect Discovery / company_homepage','Prospect PRO-DH')""",
            (stamp,),
        )
        self.conn.execute(
            "INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,queries_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("CUS-DH", "v1", "done_no_buyer", 1, json.dumps([{"category": "ai_live_public_source", "status": "completed"}]), stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,created_at,updated_at)
               VALUES('TSK-DH','CUS-DH','首触达',?,'email','A','open',1,'first_touch','awaiting_approval',1,?,?)""",
            (stamp[:10], stamp, stamp),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,contact_id,to_addr,subject,body_text,status,approval_status,created_at,updated_at)
               VALUES('EML-DH','CUS-DH','TSK-DH','CON-DH','info@pcw-test.de','Polymer additives for PCW','Dear PCW Team,','awaiting_approval','awaiting_approval',?,?)""",
            (stamp, stamp),
        )
        mail = dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-DH'").fetchone())
        self.conn.execute("UPDATE email_outbox SET content_hash=? WHERE id='EML-DH'", (EOS.compute_content_hash(mail),))
        self.conn.commit()

        with mock.patch.dict(os.environ, {"CRM_PROSPECT_PROCUREMENT_FIRST_V3": "1"}):
            res = GRR.reconcile_pending(self.conn, limit=50)
            self.assertIn("EML-DH", res["protected"])
            self.assertNotIn("EML-DH", res["held"])
            m_after = dict(self.conn.execute("SELECT review_held_at, status, approval_status FROM email_outbox WHERE id='EML-DH'").fetchone())
            self.assertIsNone(m_after["review_held_at"])
            self.assertEqual(m_after["status"], "awaiting_approval")
            self.assertEqual(m_after["approval_status"], "awaiting_approval")


if __name__ == "__main__":
    unittest.main()
