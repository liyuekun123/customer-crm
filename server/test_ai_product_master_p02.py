"""P0-2 catalogue canonical alias + discovery profile consistency checks."""
import sqlite3,unittest
import ai_product_master_service as M
import ai_commercial_context_service as CTX
import ai_sales_draft_service as W
import ai_draft_integrity_service as REVIEW
import ai_commercial_contracts as C
from test_ai_writing_three_layer_s1 import S1Contracts

class ProductMasterP02(S1Contracts):
    def test_bp12_master_uv531_alias_owns_discovery_profile(self):
        self.c.execute(
            "INSERT INTO products VALUES('BP-12','BP-12/UV-531',"
            "'紫外线吸收剂','PE film','UV-531')")
        self.c.execute(
            "INSERT INTO discovery_products VALUES("
            "'UV-531',1,'[\"PE film\"]','[\"film manufacturer\"]','[]')")
        items=M.load(self.c)
        bp=next(x for x in items if x["code"]=="BP-12")
        self.assertEqual(bp["discovery_profile_code"],"UV-531")
        self.assertTrue(bp["discovery_enabled"])
        self.assertIn("UV-531",bp["aliases"])
        self.assertIn("PE film",bp["application_keywords"])
        self.assertFalse(bp["stock_confirmed"])
        self.assertEqual(M.catalogue_index(items)["UV-531"],"BP-12")
        ctx=self.context()
        self.assertIn("BP-12",[x["code"] for x in ctx.seller_catalogue])
        self.assertTrue(REVIEW.review(ctx,C.DraftProposalV1(
            ctx.context_hash,ctx.customer_id,"email","first_touch",
            "UV-531 supply for PE packaging",
            "We supply UV-531 (BP-12) for relevant polymer needs.",
            ["UV-531"])).ready_for_human_review)
    def test_external_uv531_hint_normalized_to_bp12_not_second_product(self):
        self.c.execute(
            "INSERT INTO products VALUES('BP-12','BP-12/UV-531',"
            "'紫外线吸收剂','PE film','UV-531')")
        self.c.execute(
            "INSERT INTO discovery_products VALUES("
            "'UV-531',1,'[\"PE film\"]','[]','[]')")
        self.c.execute(
            "UPDATE crm_customer_intake SET products_json='[\"UV-531\"]'"
            " WHERE id='INT-X'")
        c=self.context()
        self.assertEqual(len([x for x in c.seller_catalogue
                              if x["code"] in ("UV-531","BP-12")]),1)
        uv=[x for x in c.seller_offer_candidates if x.get("code")=="BP-12"]
        self.assertEqual(len(uv),1)
        self.assertEqual(uv[0]["public_grade"],"UV-531")
        self.assertFalse(uv[0]["buyer_purchase_confirmed"])
    def test_non_catalogue_uv327_not_added_from_agent_hypothesis(self):
        self.c.execute(
            "UPDATE crm_customer_intake SET products_json='[\"UV-327\"]'"
            " WHERE id='INT-X'")
        c=self.context()
        self.assertNotIn("UV-327",M.catalogue_index(c.seller_catalogue))
        self.assertFalse(any(x.get("code")=="UV-327"
                             for x in c.seller_offer_candidates))
    def test_alias_conflict_cannot_silently_map_to_wrong_company_sku(self):
        products=[{"code":"BP-12","aliases":"UV-531"},
                  {"code":"UV-531","aliases":""}]
        with self.assertRaisesRegex(ValueError,"conflicting live catalogue alias"):
            M.catalogue_index(products)
    def test_discovery_active_is_not_manufacturer_or_in_stock_proof(self):
        self.c.execute(
            "UPDATE discovery_products SET is_active=0 WHERE product_code='MCA'")
        got=next(x for x in M.load(self.c) if x["code"]=="MCA")
        self.assertFalse(got["discovery_enabled"])
        self.assertTrue(got["master_listed"])
        self.assertFalse(got["stock_confirmed"])
        self.assertFalse(got["compliance_certified"])
    def test_live_master_has_no_smtp_or_other_crm_table_mutations(self):
        before=self.c.total_changes
        M.load(self.c)
        self.assertEqual(self.c.total_changes,before)
