"""End-to-end regression tests for Lanjing EU REACH SVHC & non-core rubber guardrails."""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent
REPO_ROOT = SERVER_DIR.parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import email_ai_provider as AIP
import hunter_discover_ai_service as HUNTER
import lanjing_initial_outreach_service as LJ_INITIAL
import lanjing_product_compliance_policy as COMPLIANCE


def _load_cold_review_helper():
    spec = importlib.util.spec_from_file_location(
        "cold_email_auto_review_helper",
        REPO_ROOT / "scripts" / "cold_email_auto_review_helper.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestLanjingProductCompliancePolicy(unittest.TestCase):
    def test_eu_uv326_and_dbdpe_allowed_while_annex_xiv_pops_blocked(self):
        # Per 2026-12-14 user confirmation: UV-326 and DBDPE are allowed in EU/EEA when relevant
        res_ro = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Antioxidants & light stabilizers for EFE Smart Solutions",
            "We supply AO-1010, HALS-770, and UV absorbers (UV-326, UV-329).",
            country="罗马尼亚",
        )
        self.assertEqual(res_ro["eu_svhc"], [])
        self.assertEqual(res_ro["errors"], [])

        res_it = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Flame Retardants for Engineering Polymers",
            "We supply ADP, FR-245, and DBDPE for PA/PBT compounding.",
            country="Italy",
        )
        self.assertEqual(res_it["eu_svhc"], [])
        self.assertEqual(res_it["errors"], [])

        # Annex XIV / Stockholm POPs banned grades (UV-328, DecaBDE) remain strictly blocked in EU/EEA
        res_de = COMPLIANCE.evaluate_cold_outreach_compliance(
            "UV Stabilizers for Masterbatch",
            "We supply UV-328 and DecaBDE for polymer compounding.",
            country="德国",
        )
        self.assertEqual(res_de["eu_svhc"], ["UV-328", "DecaBDE"])
        self.assertTrue(res_de["errors"])
        self.assertIn("eu_svhc_prohibited_grade:UV-328, DecaBDE", res_de["flags"])

    def test_compliant_eu_copy_and_quoted_history_not_blocked(self):
        # Quoted prior email mentioning UV-328 must not false-positive when fresh body is compliant
        body_quoted = (
            "Dear Martina,\n\n"
            "Alongside AO-1076, we supply UV-234 and NA21 for your R&D team.\n\n"
            "Best regards,\nAlex Li\n\n"
            "------------------ Original Message ------------------\n"
            "From: Alex Li <alex@lanjingchemical.com>\n"
            "Date: 2026-12-04 17:20:38\n\n"
            "> Our range includes HALS-944 and UV absorber UV-328.\n"
        )
        res = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Re: Antioxidant & UV Stabilizer Supply for Frilvam",
            body_quoted,
            country="意大利",
        )
        self.assertEqual(res["eu_svhc"], [])
        self.assertEqual(res["rubber_noncore"], [])
        self.assertEqual(res["errors"], [])

    def test_non_eu_and_verified_inbound_reply_not_blocked(self):
        res_vn = COMPLIANCE.evaluate_cold_outreach_compliance(
            "UV Stabilizers for Masterbatch",
            "We supply AO-1010, HALS-944, and UV-328.",
            country="越南",
        )
        self.assertEqual(res_vn["eu_svhc"], [])
        self.assertEqual(res_vn["errors"], [])

        res_reply = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Re: Replacement for UV-328",
            "In response to your inquiry about replacing UV-328, we recommend UV-234.",
            country="德国",
            is_verified_reply=True,
        )
        self.assertEqual(res_reply["errors"], [])

    def test_rubber_antioxidants_blocked_without_false_positive_on_r_and_d(self):
        # EML-0654 scenario
        res_bad = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Re: Polymer additive supply",
            "Your rubber antioxidant range includes 6PPD and RD, both of which we supply.",
            country="越南",
        )
        self.assertEqual(res_bad["rubber_noncore"], ["6PPD", "RD"])
        self.assertTrue(res_bad["errors"])
        self.assertIn("noncore_rubber_antioxidant:6PPD, RD", res_bad["flags"])

        # R&D team with antioxidants MUST NOT trigger RD
        res_ok = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Antioxidant Supply for Masterbatch",
            "Please forward to your R&D team evaluating antioxidant AO-1010 and AO-168.",
            country="德国",
        )
        self.assertEqual(res_ok["rubber_noncore"], [])
        self.assertEqual(res_ok["errors"], [])

    def test_cui_and_kbr_false_eu_reach_claim_blocked_while_truthful_copy_allowed(self):
        # False REACH claim on CuI/KBr MUST be blocked in cold outreach AND verified replies
        res_cold = COMPLIANCE.evaluate_cold_outreach_compliance(
            "PA66 Heat Stabilizers — CuI & KBr",
            "We supply high-purity CuI and KBr with full EU REACH coverage for your PA66 lines.",
            country="德国",
        )
        self.assertEqual(res_cold["false_eu_reach"], ["CuI", "KBr"])
        self.assertTrue(res_cold["errors"])
        self.assertIn("false_eu_reach_claim:CuI, KBr", res_cold["flags"])

        res_reply_bad = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Re: Inquiry for Copper(I) iodide",
            "Yes, our CuI (CAS 7681-65-4) is REACH registered and REACH certificates are available.",
            country="Italy",
            is_verified_reply=True,
        )
        self.assertEqual(res_reply_bad["false_eu_reach"], ["CuI"])
        self.assertTrue(res_reply_bad["errors"])

        # Truthful disclosure ("do not have EU REACH coverage") or pitching without REACH claim is ALLOWED
        res_truthful = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Re: Inquiry for CuI & KBr",
            "Please note that our CuI and KBr do not currently have EU REACH coverage.",
            country="Germany",
            is_verified_reply=True,
        )
        self.assertEqual(res_truthful["false_eu_reach"], [])
        self.assertEqual(res_truthful["errors"], [])

        res_plain = COMPLIANCE.evaluate_cold_outreach_compliance(
            "Copper-Halide Heat Stabilizers for PA6/PA66",
            "We supply high-purity CuI (CAS 7681-65-4) and KBr (CAS 7758-02-3) for polyamide compounding.",
            country="South Korea",
        )
        self.assertEqual(res_plain["false_eu_reach"], [])
        self.assertEqual(res_plain["errors"], [])

    def test_prompt_guardrails_and_hunter_eu_default_filtering(self):
        with patch("email_ai_provider.LBC.PUBLIC_BRAND", "lanjing"):
            g_init = AIP.commercial_posture_guardrail("generate_initial_outreach_v1")
            g_fu = AIP.commercial_posture_guardrail("generate_customer_followup_v1")
        for g in (g_init, g_fu):
            self.assertIn("UV-328", g)
            self.assertIn("DecaBDE", g)
            self.assertIn("UV-326 and DBDPE are NOT strictly prohibited", g)
            self.assertIn("6PPD", g)

        with patch("email_ai_provider.LBC.PUBLIC_BRAND", "ouyuan"):
            self.assertEqual(AIP.commercial_posture_guardrail("generate_initial_outreach_v1"), "")

        _, countries_eu, codes_eu = HUNTER.build_discover_query(industry="masterbatch", country="Germany")
        self.assertIn("Germany", countries_eu)
        self.assertIn("UV-326", codes_eu)

        filtered_pops = COMPLIANCE.filter_default_codes_for_countries(["AO-1010", "UV-328"], ["Germany"])
        self.assertNotIn("UV-328", filtered_pops)
        self.assertIn("UV-234", filtered_pops)

        _, countries_vn, codes_vn = HUNTER.build_discover_query(industry="masterbatch", country="Vietnam")
        self.assertIn("Vietnam", countries_vn)
        self.assertIn("UV-326", codes_vn)

    def test_cold_email_auto_review_helper_blocks_lanjing_pops_but_allows_uv326_and_ouyuan(self):
        helper = _load_cold_review_helper()
        item_uv326 = {
            "to_addr": "koutny@veltris.cz",
            "subject": "UV Absorber Supply for VELTRIS",
            "body_text": "We supply UV-326, DBDPE and UV-329 for masterbatch.",
            "customer_country": "捷克",
        }
        flags_uv326 = helper._check_static_content_flags(item_uv326, brand="lanjing", customer_country="捷克")
        self.assertFalse(any(f.startswith("eu_svhc_prohibited_grade:") for f in flags_uv326), flags_uv326)

        item_pops = {
            "to_addr": "koutny@veltris.cz",
            "subject": "UV Absorber Supply for VELTRIS",
            "body_text": "We supply UV-328 and UV-329 for masterbatch.",
            "customer_country": "捷克",
        }
        flags_lj = helper._check_static_content_flags(item_pops, brand="lanjing", customer_country="捷克")
        self.assertTrue(any(f.startswith("eu_svhc_prohibited_grade:") for f in flags_lj), flags_lj)

        # Ouyuan paper craft must never be affected
        flags_oy = helper._check_static_content_flags(item_pops, brand="ouyuan", customer_country="捷克")
        self.assertFalse(any(f.startswith("eu_svhc_prohibited_grade:") for f in flags_oy), flags_oy)

    def test_real_lanjing_initial_outreach_approval_errors_allows_uv326_dbdpe_blocks_pops(self):
        import db as CRM_DB

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "crm.db"
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        CRM_DB.init_db(conn)
        conn.execute(
            "INSERT INTO customers(id,name,domain,country,status,excluded) VALUES('CUS-T1','VELTRIS','veltris.cz','捷克','待背调',0)"
        )
        conn.execute(
            "INSERT INTO contacts(id,customer_id,name,role,email,verify_result,email_mx) VALUES('CON-T1','CUS-T1','Petr Koutny','MD','koutny@veltris.cz','通过',1)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category) VALUES('UV-326','UV-326','UV吸收剂'),('UV-329','UV-329','UV吸收剂'),('UV-234','UV-234','UV吸收剂'),('DBDPE','DBDPE','阻燃剂')"
        )
        conn.commit()

        row_bad = {
            "id": "EML-T1",
            "customer_id": "CUS-T1",
            "contact_id": "CON-T1",
            "to_addr": "koutny@veltris.cz",
            "cc": None,
            "subject": "UV Absorbers for VELTRIS",
            "body_text": "We supply UV-328 and UV-329.",
            "body_html": None,
            "status": "awaiting_approval",
            "reply_to_inbound_id": None,
            "in_reply_to": None,
            "references_json": "[]",
            "mailbox_account_id": None,
            "sales_owner_user_id": "usr_alex",
            "ai_metadata_json": None,
        }
        row_good = dict(row_bad, id="EML-T2", body_text="We supply UV-326, DBDPE, and UV-329.")

        with (
            patch("lanjing_initial_outreach_service.LBC.PUBLIC_BRAND", "lanjing"),
            patch("lanjing_initial_outreach_service._facts", return_value=({"id": "CUS-T1", "name": "VELTRIS", "country": "捷克", "excluded": 0}, {})),
            patch("sales_recipient_policy.errors", return_value=[]),
            patch("qev_delivery_policy.errors", return_value=[]),
            patch("lanjing_initial_outreach_service._restriction_errors", return_value=[]),
            patch("multi_sales_sent_parent_proof.exact_parent", return_value=None),
        ):
            errs_bad = LJ_INITIAL.approval_errors(conn, row_bad)
            errs_good = LJ_INITIAL.approval_errors(conn, row_good)

        self.assertTrue(any("UV-328" in e and "POPs" in e for e in errs_bad), errs_bad)
        self.assertFalse(any("UV-326" in e or "DBDPE" in e or "POPs" in e for e in errs_good), errs_good)


if __name__ == "__main__":
    unittest.main()
