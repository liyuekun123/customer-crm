"""No model-grade fabrication, no unattended promotion or outreach."""
import sqlite3
import unittest
from unittest.mock import patch

import db
import prospect_promotion_service as P
import prospect_category_promotion_service as C

NOTE="人工核对了公司官网的助剂经营说明和销售邮箱，确认按类别建立潜客档案，但没有具体牌号采购证据。"


class ProductionCategoryTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        p=patch.object(C.CRS,"active_company",return_value="LANJING")
        p.start();self.addCleanup(p.stop)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
              id,company_name,country,domain,website,buyer_fit,
              country_validation_status,discovery_status,review_priority,
              contact_research_attempts,created_at,updated_at)
              VALUES('PRO-PROD','Atlas Masterbatch Co., Ltd.','Thailand',
              'atlasmasterbatch.example','https://atlasmasterbatch.example',
              'target_buyer','confirmed','discovered',82,2,?,?)""",
            (now,now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
              id,candidate_id,evidence_type,source_url,raw_text,created_at)
              VALUES('PEV-PROD','PRO-PROD','website_page',
              'https://atlasmasterbatch.example/products',
              'Atlas Masterbatch Co., Ltd. Thailand. Our products: We manufacture UV Stabilizer Masterbatch for PP and PE films to improve sunlight durability and outdoor polymer performance.',?)""",
            (now,),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,email,source_url,source_type,
               verification_status,role_type,is_gateway,confidence,
               created_at,updated_at)
              VALUES('PEC-PROD','PRO-PROD','info@atlasmasterbatch.example',
              'https://atlasmasterbatch.example/contact','company_contact_page',
              'accepted','general',1,0.9,?,?)""",(now,now),
        )
        self.conn.commit()

    def preflight(self):
        return P.category_promotion_preflight(self.conn,"PRO-PROD")

    def promote(self,**options):
        payload={
            "actor":"human_category_review",
            "category_review_hash":self.preflight()["review_hash"],
            "category_confirmation":C.REQUIRED_CONFIRMATION,
            "category_note":NOTE,
        }
        payload.update(options)
        return P.promote_candidate(self.conn,"PRO-PROD",**payload)

    def test_real_human_signature_creates_only_crm_customer_and_contact(self):
        g=self.preflight()
        self.assertTrue(g["eligible"],g["reasons"])
        self.assertEqual(g["categories"],["UV Stabilization"])
        self.assertFalse(g["outbound_authorized"])
        before={table:self.conn.execute("SELECT COUNT(*) FROM "+table).fetchone()[0]
                for table in ("customers","contacts","email_outbox","whatsapp_outbox")}
        r=self.promote()
        self.conn.commit()
        self.assertTrue(r["category_promotion"])
        self.assertFalse(r["outbound_authorized"])
        self.assertEqual({t:self.conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]-v
            for t,v in before.items()},
            {"customers":1,"contacts":1,"email_outbox":0,"whatsapp_outbox":0})
        note=self.conn.execute("SELECT notes FROM customers WHERE id=?",(r["customer_id"],)).fetchone()["notes"]
        self.assertIn("具体 SKU 采购未证实",note)
        for n in ("search","create_automated_outbox"):
            self.assertNotIn("自动发送",note)

    def test_readonly_category_preflight_includes_verified_official_contact(self):
        self.conn.execute("PRAGMA query_only=ON")
        try:
            result=self.preflight()
            self.assertTrue(result["eligible"],result["reasons"])
            self.assertEqual(len(result["eligible_contacts"]),1)
            self.assertEqual(result["eligible_contacts"][0]["email"],
                             "info@atlasmasterbatch.example")
            self.assertTrue(result["eligible_contacts"][0]["is_gateway"])
            self.assertEqual(result["eligible_contacts"][0]["source_url"],
                             "https://atlasmasterbatch.example/contact")
        finally:
            self.conn.execute("PRAGMA query_only=OFF")

    def test_one_click_router_uses_only_accepted_official_facts_and_is_idempotent(self):
        import os
        import tempfile
        import router_discovery as ROUTER
        with tempfile.TemporaryDirectory(prefix="category-one-click-fake-") as folder:
            path=os.path.join(folder,"synthetic.db")
            with sqlite3.connect(path) as dest:
                self.conn.backup(dest)
            with patch.object(ROUTER,"get_conn",side_effect=lambda:db.get_conn(path)):
                response=ROUTER.add_to_customer_pool("PRO-PROD")
                self.assertTrue(response["created"])
                self.assertTrue(response["category_promotion"])
                self.assertFalse(response["outbound_authorized"])
                customer=response["customer_id"]
                # Double click/retry must not create another customer/contact.
                again=ROUTER.add_to_customer_pool("PRO-PROD")
                self.assertFalse(again["created"])
                self.assertEqual(again["customer_id"],customer)
            with sqlite3.connect(path) as check:
                check.row_factory=sqlite3.Row
                self.assertEqual(check.execute("SELECT COUNT(*) FROM customers").fetchone()[0],1)
                self.assertEqual(check.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],1)
                self.assertEqual(check.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
                self.assertEqual(check.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)
                notes=check.execute("SELECT notes FROM customers WHERE id=?",(customer,)).fetchone()["notes"]
                self.assertIn("用户点击",notes)
                self.assertIn("具体 SKU 采购未证实",notes)
                self.assertNotIn("人工核对了",notes)
                audit=check.execute("SELECT COUNT(*) FROM change_log WHERE entity='prospect_candidates' AND entity_id='PRO-PROD' AND field='crm_customer_id' AND actor='human_category_review'").fetchone()[0]
                self.assertEqual(audit,1)

    def test_one_click_legacy_sku_only_hold_is_eligible_without_extra_review(self):
        import os
        import tempfile
        import router_discovery as ROUTER
        with tempfile.TemporaryDirectory(prefix="category-legacy-hold-") as folder:
            path=os.path.join(folder,"synthetic.db")
            with sqlite3.connect(path) as dest:
                self.conn.backup(dest)
            with sqlite3.connect(path) as check:
                check.execute(
                    """UPDATE prospect_candidates
                       SET discovery_status='on_hold',
                           contact_research_outcome='relevant_gateway_guard_blocked',
                           hold_reason='Provider 已确认相关；但 Promotion Guard 尚未满足：缺少产品匹配证据。'
                       WHERE id='PRO-PROD'"""
                )
                check.commit()
            with patch.object(ROUTER,"get_conn",side_effect=lambda:db.get_conn(path)):
                preflight=ROUTER.category_promotion_preflight("PRO-PROD")
                self.assertTrue(preflight["eligible"],preflight["reasons"])
                self.assertTrue(preflight["requires_human_hold_override"])
                result=ROUTER.add_to_customer_pool("PRO-PROD")
                self.assertTrue(result["created"])
                self.assertFalse(result["outbound_authorized"])
                repeat=ROUTER.add_to_customer_pool("PRO-PROD")
                self.assertEqual(result["customer_id"],repeat["customer_id"])
                self.assertFalse(repeat["created"])
            with sqlite3.connect(path) as check:
                self.assertEqual(check.execute("SELECT COUNT(*) FROM customers").fetchone()[0],1)
                self.assertEqual(check.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_one_click_router_does_not_bypass_blocked_preflight(self):
        import os
        import tempfile
        import router_discovery as ROUTER
        from fastapi import HTTPException
        with tempfile.TemporaryDirectory(prefix="category-one-click-deny-") as folder:
            path=os.path.join(folder,"synthetic.db")
            with sqlite3.connect(path) as dest:
                self.conn.backup(dest)
            with sqlite3.connect(path) as check:
                check.execute("UPDATE prospect_contacts SET verification_status='pending' WHERE candidate_id='PRO-PROD'")
                check.commit()
            with patch.object(ROUTER,"get_conn",side_effect=lambda:db.get_conn(path)):
                with self.assertRaises(HTTPException) as failure:
                    ROUTER.add_to_customer_pool("PRO-PROD")
                self.assertEqual(failure.exception.status_code,409)
                self.assertIn("官网",failure.exception.detail)
            with sqlite3.connect(path) as check:
                self.assertEqual(check.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
                self.assertEqual(check.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_unsigned_or_stale_review_is_rejected(self):
        good=self.preflight()
        for params in (
            {"actor":"agent"},
            {"actor":"worker"},
            {"category_review_hash":"stale"},
            {"category_confirmation":"我同意"},
            {"category_note":"太短"},
        ):
            with self.subTest(params=params),self.assertRaises(P.PromotionError):
                self.promote(**params)
        self.conn.execute(
            """UPDATE prospect_evidence SET raw_text=raw_text||' Supplemented more category evidence'
               WHERE id='PEV-PROD'""",
        )
        self.assertNotEqual(good["review_hash"],self.preflight()["review_hash"])
        with self.assertRaises(P.PromotionError):
            self.promote(category_review_hash=good["review_hash"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_safety_rejections(self):
        cases=(
            ("UPDATE prospect_candidates SET discovery_status='rejected' WHERE id='PRO-PROD'","未晋升"),
            ("UPDATE prospect_candidates SET discovery_status='on_hold',contact_research_outcome='provider_retry' WHERE id='PRO-PROD'","暂停"),
            ("UPDATE prospect_candidates SET country_validation_status='likely' WHERE id='PRO-PROD'","国家"),
            ("UPDATE prospect_candidates SET buyer_fit='supplier_peer' WHERE id='PRO-PROD'","买家"),
            ("UPDATE prospect_candidates SET company_name='Search News Contact Welcome Plastic' WHERE id='PRO-PROD'","企业"),
            ("UPDATE prospect_contacts SET email='sales@gmail.com' WHERE id='PEC-PROD'","官网"),
            ("UPDATE prospect_evidence SET source_url='https://third-party.example/product' WHERE id='PEV-PROD'","官网"),
            ("UPDATE prospect_evidence SET source_url='https://atlasmasterbatch.example/careers' WHERE id='PEV-PROD'","官网"),
            ("UPDATE prospect_evidence SET raw_text='Home Products UV Stabilizer Antioxidant Flame Retardant Contact Careers About Plastic and Rubber our products include UV Stabilizer masterbatch' WHERE id='PEV-PROD'","官网"),
        )
        for sql,label in cases:
            self.conn.execute("SAVEPOINT test_change")
            self.conn.execute(sql)
            g=self.preflight()
            self.assertFalse(g["eligible"],(label,g))
            with self.assertRaises(P.PromotionError):
                self.promote()
            self.conn.execute("ROLLBACK TO test_change")
            self.conn.execute("RELEASE test_change")

    def test_legacy_gateway_hold_allowed_only_with_human_signoff(self):
        self.conn.execute(
            """UPDATE prospect_candidates
               SET discovery_status='on_hold',
                   contact_research_outcome='relevant_gateway_guard_blocked',
                   hold_reason='Promotion Guard 尚未满足：缺少产品匹配证据'
               WHERE id='PRO-PROD'""",
        )
        g=self.preflight()
        self.assertTrue(g["eligible"],g["reasons"])
        self.assertTrue(g["requires_human_hold_override"])
        with self.assertRaises(P.PromotionError):
            P.promote_candidate(self.conn,"PRO-PROD",actor="agent")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_navigation_category_is_skipped_in_favor_of_real_offering(self):
        import prospect_category_production as PRODUCTION
        company="Optimal Tech Co., Ltd."
        navigation=(
            "Products top of page Plastic & Rubber Organic Pigments "
            "Titanium Dioxide Flame Retardant Plasticizer Pigment Cortec "
            "About Optimal Industry Products News & Newsletter Careers Contact "
            "We warmly invite you to explore our comprehensive range of "
            "high-quality chemical products and services. "
        )
        offering=(
            "FLAME RETARDANT Optimal Tech Co., Ltd. is one of the leading "
            "flame retardant distributors in Thailand. We supply a wide "
            "range of flame retardant additive for plastics, textiles, "
            "surface finishes and coatings."
        )
        self.conn.execute(
            """UPDATE prospect_evidence SET raw_text=?,source_url=?
               WHERE candidate_id='PRO-PROD'""",
            (navigation+offering,"https://atlasmasterbatch.example/products"),
        )
        proofs,_=PRODUCTION._evidence(
            self.conn,"PRO-PROD","atlasmasterbatch.example",
        )
        self.assertEqual(len(proofs),1)
        self.assertIn("We supply",proofs[0]["excerpt"])
        self.assertNotIn("About Optimal Industry Products News",proofs[0]["excerpt"])

    def test_downstream_manufacturer_qualifies_for_human_category_only(self):
        # Synthetic end user does not publicize an additive or specific SKU.
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id='PRO-PROD'",
            ("Atlas Masterbatch Co., Ltd. Thailand is a downstream plastics "
             "converter. We manufacture custom color masterbatches for "
             "polypropylene and polyethylene films in our own compounding "
             "facility. Our team supplies local packaging processors and "
             "develops polymer formulations for packaging applications.",),
        )
        result=self.preflight()
        self.assertTrue(result["eligible"],result["reasons"])
        self.assertEqual(result["categories"],["Masterbatch Production"])
        self.assertFalse(result["sku_purchase_proven"])
        self.assertFalse(result["automatic_promotion"])
        self.assertFalse(result["outbound_authorized"])
        self.assertEqual(result["evidence"][0]["evidence_tier"],
                         "first_party_downstream_application")
        from category_first_touch_service import _message, _source_category
        self.assertEqual(_source_category(
            "产品类别：Masterbatch Production；具体 SKU 采购未证实"),
            ["Masterbatch Production"])
        _,body=_message({"name":"Atlas Masterbatch Co., Ltd."},result["categories"])
        self.assertIn("masterbatch production",body)
        self.assertIn("whether your team evaluates or sources",body)
        self.assertNotIn("currently purchase",body)
        with self.assertRaises(P.PromotionError):
            P.promote_candidate(self.conn,"PRO-PROD",actor="agent")

    def test_agent_reuses_cached_downstream_evidence_without_more_research(self):
        import agent_work_service as AGENT
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id='PRO-PROD'",
            ("Atlas Masterbatch Co., Ltd. We manufacture color masterbatches "
             "and polymer compounds for polypropylene film converters. "
             "Our company develops custom blends in its production facility "
             "for downstream packaging manufacturers and consumers.",),
        )
        prospect=dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-PROD'").fetchone())
        self.assertEqual(
            AGENT._category_evidence_handoff(self.conn, prospect),
            "category_review",
        )
        self.assertEqual(
            self.conn.execute("SELECT contact_research_attempts FROM prospect_candidates "
                              "WHERE id='PRO-PROD'").fetchone()[0],
            2,
        )

    def test_menu_and_third_party_do_not_become_application_proof(self):
        import prospect_category_production as PRODUCTION
        misleading=("Home About Products Contact Careers Search menu: "
                    "We manufacture masterbatch for the plastics industry "
                    "and operate in worldwide markets. Contact us for more "
                    "information about our services and activities in the "
                    "industry. Home About News Newsletter Products Careers.")
        self.conn.execute("UPDATE prospect_evidence SET raw_text=?,source_url=? "
                          "WHERE candidate_id='PRO-PROD'",
                          (misleading,"https://atlasmasterbatch.example/careers"))
        self.assertFalse(PRODUCTION._evidence(self.conn,"PRO-PROD", "atlasmasterbatch.example")[0])
        self.conn.execute("UPDATE prospect_evidence SET source_url=? "
                          "WHERE candidate_id='PRO-PROD'",
                          ("https://third-party.example/products",))
        self.assertFalse(PRODUCTION._evidence(self.conn,"PRO-PROD", "atlasmasterbatch.example")[0])

    def test_category_preflight_read_only_even_under_query_only(self):
        self.conn.execute("PRAGMA query_only=ON")
        try:
            result=self.preflight()
            self.assertTrue(result["eligible"],result["reasons"])
            self.assertFalse(result["outbound_authorized"])
        finally:
            self.conn.execute("PRAGMA query_only=OFF")

    def test_explicit_local_language_masterbatch_manufacturing(self):
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id='PRO-PROD'",
            ("Atlas Thailand fabrica productos para la industria plástica. "
             "Nuestra empresa está especializada en la investigación, "
             "desarrollo y producción de Masterbatch de color para "
             "películas de polipropileno y artículos de envase. "
             "Los productos se fabrican en nuestras instalaciones "
             "y vendemos a transformadores de polímeros.",),
        )
        result=self.preflight()
        self.assertTrue(result["eligible"],result["reasons"])
        self.assertIn("Masterbatch Production",result["categories"])
        self.assertFalse(result["sku_purchase_proven"])

    def test_italian_antioxidant_ingredient_requires_specific_offering(self):
        import prospect_category_production as PRODUCTION
        sample=(
            "Tecnomaster: produttori di masterbatches in Italia. "
            "Stabilizzante termico PA B 1171/20 per poliammide. "
            "Un aiuto contro il viraggio e l'ossidazione delle poliammidi. "
            "Il nostro Stabilizzante termico PA B1171/20 grazie alla sua "
            "formulazione di antiossidanti previene l'ossidazione causata "
            "dalle alte temperature. I nostri prodotti per materie plastiche "
            "sono formulati per la lavorazione industriale."
        )
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id='PRO-PROD'",
            (sample,),
        )
        evidence,_=PRODUCTION._evidence(
            self.conn,"PRO-PROD","atlasmasterbatch.example"
        )
        self.assertIn("Antioxidant",[x["category"] for x in evidence])
        self.assertTrue(all(not x["sku_proof"] for x in evidence))

    def test_italian_antioxidant_in_menu_alone_is_not_enough(self):
        import prospect_category_production as PRODUCTION
        menu=(
            "Menu Home Chi siamo Prodotti Antiossidanti Stabilizzanti UV "
            "Contatti News Ultime notizie Azienda Chi siamo. "
            "La nostra azienda produce materie plastiche e prodotti "
            "tecnici avanzati per applicazioni industriali. "
            "Siamo presenti in Italia da molti anni."
        )
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text=? WHERE candidate_id='PRO-PROD'",
            (menu,),
        )
        evidence,_=PRODUCTION._evidence(
            self.conn,"PRO-PROD","atlasmasterbatch.example"
        )
        self.assertFalse(evidence,evidence)


if __name__=="__main__":
    unittest.main()
