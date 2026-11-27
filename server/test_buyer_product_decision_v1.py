"""Synthetic, read-only buyer evidence and product decision regression suite."""
import json
import sqlite3
import unittest

import buyer_product_decision_service as D


class BuyerProductDecisionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.executescript("""
            CREATE TABLE prospect_candidates(id TEXT PRIMARY KEY,crm_customer_id TEXT);
            CREATE TABLE prospect_evidence (
                id TEXT,evidence_type TEXT,candidate_id TEXT,
                source_url TEXT,raw_text TEXT,metadata_json TEXT,
                observed_at TEXT,created_at TEXT);
            INSERT INTO prospect_candidates VALUES('PRO-T','CUS-T');
        """)
        self.customer={"id":"CUS-T","domain":"example.test","source_ref":"PRO-T"}
        self.offers=[{"code":"MDH","category":"Flame Retardant"},
                     {"code":"HALS-770","category":"Light Stabilizer"},
                     {"code":"DBDPE","category":"Flame Retardant"}]
        self.official=[{"url":"https://example.test/products/uv",
                        "summary":"Official listing: HALS-770 for light stabilization."},
                       {"url":"https://unrelated.test/products/dbdpe",
                        "summary":"DBDPE official manufacturer listing - different company."}]

    def tearDown(self):
        self.db.close()

    def trade(self, description, date="2021-06-14", relation="importer", url="https://trade.test/shipment/1"):
        self.db.execute("INSERT INTO prospect_evidence VALUES(?,?,?,?,?,?,?,?)",(
            "EV-"+str(self.db.execute("SELECT count(*) FROM prospect_evidence").fetchone()[0]),
            "manual_trade_public","PRO-T",url,"",
            json.dumps({"relation":relation,"product_description":description,
                        "shipment_date":date}),date,"2026-11-12"))

    def decide(self, offers=None, **kwargs):
        return D.decide(self.db,self.customer,
                        self.offers if offers is None else offers,
                        official_evidence=self.official,
                        as_of="2026-11-12",**kwargs)

    def test_historical_trade_outweighs_official_hals_listing_without_current_demand(self):
        self.trade("MAGNESIUM HYDROXIDE (STEARIC COATED) GRADE 6000 S")
        self.db.execute("PRAGMA query_only=ON")
        d=self.decide()
        self.assertEqual(d["primary_product"],"MDH")
        self.assertTrue(any(x["code"]=="HALS-770" for x in d["comparisons"]))
        self.assertFalse(d["buyer_current_demand_assumed"])
        self.assertEqual(d["ranking"][0]["evidence"][0]["event_date"],"2021-06-14")
        self.assertEqual(d["ranking"][0]["evidence"][0]["claim_scope"],
                         "historical_import_not_current_demand")
        self.assertFalse(any(x["code"]=="DBDPE" and x["scores"]["purchase_evidence"]
                             for x in d["ranking"]))
        self.assertEqual(d["send_permission"],"none")
        json.dumps(d)

    def test_strong_evidence_cannot_authorize_missing_seller_grade(self):
        self.trade("MAGNESIUM HYDROXIDE (STEARIC COATED) GRADE 6000 S")
        d=self.decide(offers=[self.offers[1]])
        self.assertEqual(d["primary_product"],"HALS-770")
        self.assertTrue(any(x["code"]=="MDH" and
                            x["offer_status"]=="supply_not_authorized"
                            for x in d["unconfirmed_opportunities"]))

    def test_nonbuyer_trade_relation_and_snippets_are_not_purchase_proof(self):
        self.trade("Magnesium Hydroxide",relation="exporter")
        self.db.execute("INSERT INTO prospect_evidence VALUES(?,?,?,?,?,?,?,?)",
                        ("SNIP","purchase_signal","PRO-T","https://search.test/result","",
                         json.dumps({"items":[{"source_type":"search_snippet",
                             "relation":"importer","product_description":"Magnesium Hydroxide",
                             "source_url":"https://search.test/result"}]}),"",""))
        d=self.decide()
        self.assertEqual(d["primary_product"],"HALS-770")
        self.assertEqual(next(x for x in d["ranking"] if x["code"]=="MDH")
                         ["scores"]["purchase_evidence"],0)

    def test_real_buyer_reply_can_change_priority(self):
        self.trade("Magnesium Hydroxide",date="2021-06-14")
        d=self.decide(stage="reply",buyer_messages=[{
            "verified_inbound":True,"body_text":"Please quote HALS-770 for trial.",
            "received_at":"2026-11-12"}])
        self.assertEqual(d["primary_product"],"HALS-770")
        self.assertEqual(d["ranking"][0]["evidence"][0]["kind"],"buyer_request")
        self.assertFalse(d["buyer_current_demand_assumed"])

    def test_untrusted_unsent_message_does_not_override_record(self):
        self.trade("Magnesium Hydroxide",date="2021-06-14")
        d=self.decide(buyer_messages=[{
            "verified_inbound":False,"body_text":"Please quote DBDPE",
            "received_at":"2026-11-12"}])
        self.assertEqual(d["primary_product"],"MDH")

    def test_legacy_schema_or_no_products_yields_advisory_not_block(self):
        tiny=sqlite3.connect(":memory:")
        try:
            d=D.decide(tiny,self.customer,[],official_evidence=self.official,
                       as_of="2026-11-12")
            self.assertIsNone(d["primary_product"])
            self.assertTrue(d["advisory_only"])
            self.assertEqual(d["send_permission"],"none")
        finally:
            tiny.close()

    def test_followup_keeps_existing_product_scope_and_stable_decision(self):
        self.trade("Magnesium Hydroxide",date="2021-06-14")
        d=self.decide(offers=[self.offers[1]],stage="followup",
                      include_unoffered=False)
        self.assertEqual(d["primary_product"],"HALS-770")
        self.assertEqual(d["unconfirmed_opportunities"],[])
        self.assertEqual(d["send_permission"],"none")
        self.assertEqual(d, self.decide(offers=[self.offers[1]],
                         stage="followup",include_unoffered=False))

    def test_real_email_model_override_reconciles_final_grade_with_audit(self):
        from buyer_product_decision_service import reconcile_model_choice
        allowed=[{"code":"AO-1010"},{"code":"HALS-770"}]
        initial=D.decide(
            self.db,self.customer,allowed,official_evidence=[],
            preselected=allowed,as_of="2026-11-12")
        self.assertEqual(initial["primary_product"],"AO-1010")
        proposed={
            "focus_products":["HALS-770"],
            "draft_strategy":"UV 770 regulatory listing is a lead, not a proven purchase.",
            "research":{"sources":[
                {"url":"https://dgtr.gov.in/example.pdf",
                 "title":"DGTR government list",
                 "finding":"Listed as a known importer or user; not proof of purchase."},
                {"url":"javascript:alert(1)","title":"Invalid URI"},
                {"url":"https://unsafe.example/page\nother","title":"Broken URI"},
            ]},
        }
        final=reconcile_model_choice(
            initial,proposed,
            subject="HALS-770 supply for UV masterbatch",
            body="Dear Buyer, we can discuss HALS-770 documentation.",
            allowed_products=allowed)
        self.assertEqual(final["primary_product"],"HALS-770")
        self.assertEqual(final["pre_model_primary_product"],"AO-1010")
        self.assertEqual(final["provider_override"]["to"],"HALS-770")
        self.assertTrue(any(x["code"]=="AO-1010" for x in final["comparisons"]))
        self.assertEqual(len(final["provider_claimed_sources"]),1)
        self.assertEqual(final["provider_claimed_sources"][0]["verification_status"],
                         "provider_reported_not_independently_verified")
        self.assertEqual(final["ranking"],initial["ranking"])
        self.assertEqual(final["send_permission"],"none")
        self.assertFalse(final["buyer_current_demand_assumed"])
        self.assertEqual(initial["primary_product"],"AO-1010")  # immutable input

    def test_model_override_never_selects_unapproved_or_unmentioned_grade(self):
        original=D.decide(self.db,self.customer,[{"code":"HALS-770"}],
                          as_of="2026-11-12")
        for focus,body,expected in (
            (["DBDPE"],"We can offer DBDPE instead.",None),
            (["HALS-770"],"We can discuss light stabilizer supply.",None),
            (["HALS-770"],"We can discuss HALS-770 supply.","HALS-770"),
        ):
            with self.subTest(focus=focus,body=body):
                final=D.reconcile_model_choice(
                    original,{"focus_products":focus},body=body,
                    subject="Stabilizer supply",
                    allowed_products=[{"code":"HALS-770"}])
                self.assertEqual(final["primary_product"],expected)
                self.assertEqual(final["send_permission"],"none")


if __name__=="__main__":
    unittest.main()
