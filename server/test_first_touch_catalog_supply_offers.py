"""Supplier category offers require owner nomination plus first party company evidence."""
from __future__ import annotations
import json,sqlite3,tempfile,unittest
from pathlib import Path
import db
import first_touch_catalog_supply_offers as S
import first_touch_evidence_brief as E

class CatalogueFamilySellerOfferTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=str(Path(self.tmp.name)/"catalogue_test.sqlite")
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,status,source_primary,notes)
               VALUES('CUS-SELLER','Fictional PE Bags','fictionalpe.example',
                      '待开发','Customer Intake',
                      '用户名片：polyethylene bags film manufacturer; UV category interest')""")
        for code,alias,category in (
            ('BP-12','UV-531','紫外线吸收剂'),
            ('HALS-944','','受阻胺光稳定剂'),
            ('HALS-622','','受阻胺光稳定剂'),
            ('HALS-770','','受阻胺光稳定剂')):
            self.conn.execute(
                "INSERT INTO products(code,name,category,aliases) VALUES(?,?,?,?)",
                (code,code,category,alias))
        for code,category in (
            ('UV-531','UV Absorber'),('HALS-944','HALS'),
            ('HALS-622','HALS'),('HALS-770','HALS')):
            self.conn.execute(
                "INSERT OR REPLACE INTO discovery_products(product_code,category,is_active) VALUES(?,?,1)",
                (code,category))
        self.conn.execute(
            """INSERT INTO crm_customer_intake(
                    id,owner_user_id,source,request_key,name,domain,status,
                    customer_id,created_at,updated_at,products_json)
                VALUES('INT-TEST','usr_alex','external_agent','seller-family-01',
                    'Fictional PE Bags','fictionalpe.example','created_hold',
                    'CUS-SELLER','2026-11-12 09:00:00','2026-11-12 09:00:00',?)""",
            (json.dumps(["UV absorbers for film","HALS light stabilizers"],ensure_ascii=False),))
        self.conn.execute(
            """INSERT INTO crm_intake_research_jobs(
                  id,intake_id,customer_id,status,due_at,created_at,
                  updated_at,result_json)
               VALUES('IRJ-T','INT-TEST','CUS-SELLER','done',
                  '2026-11-12 10:00:00','2026-11-12 10:00:00',
                  '2026-11-12 10:00:00',?)""",
            (json.dumps({"official_findings":[{
                "site":"https://fictionalpe.example/about",
                "company_type":"bag production",
                "application_page_excerpts":[]
            }]}),))
        self.conn.commit()

    def test_category_offer_from_seller_catalog_not_buyer_grade_proof(self):
        ranked=S.offer_codes(self.conn,'CUS-SELLER')
        self.assertEqual(len(ranked),3)
        self.assertIn('UV-531',ranked)
        self.assertTrue(any(x.startswith('HALS-') for x in ranked))
        catalog={str(x['code']):dict(x) for x in self.conn.execute('SELECT * FROM products')}
        ranked_codes=[x['code'] for x in S.provider_options(
                         self.conn,'CUS-SELLER',catalog)]
        self.assertIn('BP-12',ranked_codes)
        self.assertTrue(any(x.startswith('HALS-') for x in ranked_codes))
        row={'customer_id':'CUS-SELLER','ai_provider':'codex',
             'ai_metadata_json':json.dumps({'trial_inquiry_only':True,
                'grounded_copy_evidence':{
                  'seller_offer_candidates':[],'official_application_terms':[]}}),
             'subject':'UV supply for PE bags',
             'body_text':("We supply UV-531 (BP-12), HALS-944 and HALS-622. "
                          "Would these grades be relevant to your sourcing?")}
        self.assertEqual(E.approval_grade_errors(self.conn,row),[])
        row['body_text']="Your company currently uses HALS-944 in all your bags."
        self.assertEqual(E.approval_grade_errors(self.conn,row),[])
        row['body_text']="We supply HALS-770."
        # HALS-770 is real seller catalogue stock scope; original intake
        # not naming that exact SKU must no longer block a supply intro.
        self.assertEqual(E.approval_grade_errors(self.conn,row),[])
        row['body_text']="We supply HALS-9999."
        self.assertTrue(E.approval_grade_errors(self.conn,row))

    def test_requires_category_owner_intake_and_official_company_evidence(self):
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-TEST'",
            (json.dumps(["UV absorbers"]),))
        self.assertEqual(S.offer_codes(self.conn,'CUS-SELLER'),['UV-531'])
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-TEST'",
            (json.dumps(["HALS"]),))
        self.assertTrue(all(x.startswith("HALS-")
            for x in S.offer_codes(self.conn,'CUS-SELLER')))
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-TEST'",
            (json.dumps(["UV absorbers","HALS"]),))
        self.conn.execute(
            "UPDATE crm_intake_research_jobs SET result_json=? WHERE id='IRJ-T'",
            (json.dumps({"official_findings":[{"site":"https://unrelated.example/"}]}),))
        self.assertTrue(S.offer_codes(self.conn,'CUS-SELLER'))
        self.conn.execute(
            "UPDATE crm_intake_research_jobs SET status='pending' WHERE id='IRJ-T'")
        self.assertTrue(S.offer_codes(self.conn,'CUS-SELLER'))
        # Research can be unavailable or invalid but authentic supplier
        # options still survive from previously recorded category/app clues.
        self.conn.execute(
            "UPDATE crm_intake_research_jobs SET status='done',"
            "result_json='{broken JSON' WHERE id='IRJ-T'")
        self.assertTrue(S.offer_codes(self.conn,'CUS-SELLER'))

    def test_bare_ao_grade_nomination_works_without_english_family_label(self):
        self.conn.execute("UPDATE customers SET source_primary='Prospect Discovery',"
            "notes='Customer compounds polypropylene masterbatch. AO-1010',"
            "profile_md='' WHERE id='CUS-SELLER'")
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json='[]' WHERE id='INT-TEST'")
        self.conn.execute(
            "UPDATE crm_intake_research_jobs SET status='pending' WHERE id='IRJ-T'")
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category) "
            "VALUES('AO-1010','AO-1010','抗氧剂')")
        self.conn.execute(
            """INSERT INTO discovery_products(
                 product_code,category,application_keywords_json,
                 buyer_type_keywords_json,is_active)
               VALUES('AO-1010','Antioxidant',
                 '["polypropylene","masterbatch"]',
                 '["masterbatch manufacturer"]',1)
               ON CONFLICT(product_code) DO UPDATE SET is_active=1,
                 application_keywords_json='["polypropylene","masterbatch"]'""")
        self.assertIn('AO-1010',S.offer_codes(self.conn,'CUS-SELLER'))

    def test_other_industry_rubber_and_bad_research_do_not_block_supplier_offer(self):
        self.conn.execute(
            "UPDATE customers SET source_primary='Exhibition Card',"
            "notes='Tire retreading rubber cushion compounds; 6PPD rubber antidegradant',"
            "profile_md='' WHERE id='CUS-SELLER'")
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json='[]' WHERE id='INT-TEST'")
        self.conn.execute(
            "UPDATE crm_intake_research_jobs SET result_json='{invalid',"
            "status='done' WHERE id='IRJ-T'")
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category) "
            "VALUES('6PPD','6PPD','橡胶防老剂')")
        self.conn.execute(
            """INSERT INTO discovery_products(product_code,category,
                 application_keywords_json,buyer_type_keywords_json,is_active)
               VALUES('6PPD','Rubber Antidegradant',
                 '["tire rubber","retread compounds"]',
                 '["rubber compound manufacturer"]',1)
               ON CONFLICT(product_code) DO UPDATE SET is_active=1,
                 application_keywords_json='["tire rubber","retread compounds"]'""")
        self.assertIn('6PPD',S.offer_codes(self.conn,'CUS-SELLER'))
        self.assertEqual(S.provider_options(
             self.conn,'CUS-SELLER',{'6PPD':{'category':'橡胶防老剂'}})[0]['buyer_purchase_confirmed'],
             False)

    def test_machine_supplier_serving_masterbatch_gets_no_automatic_ao_grade(self):
        self.conn.execute(
            """UPDATE customers SET name='Synthetic Equipment Systems',
               customer_type=NULL,
               notes='Industrial supplier of vacuum conveyors and X-ray inspection.',
               profile_md='JOTAM Industrial Supplier: vacuum lifter, metal detector, '
                          || 'check weigher, industrial manipulator. '
                          || '官网行业分类（机器识别，待核验）：masterbatch '
                          || '候选相关产品：AO-1010'
               WHERE id='CUS-SELLER'""")
        self.conn.execute(
            "UPDATE crm_customer_intake SET products_json=? WHERE id='INT-TEST'",
            (json.dumps(["antioxidants", "masterbatch"]),))
        self.conn.execute(
            "INSERT OR IGNORE INTO products(code,name,category) "
            "VALUES('AO-1010','AO-1010','抗氧剂')")
        self.conn.execute(
            """INSERT INTO discovery_products(
                  product_code,category,application_keywords_json,
                  buyer_type_keywords_json,is_active)
               VALUES('AO-1010','Antioxidant','["masterbatch"]',
                      '["masterbatch manufacturer"]',1)
               ON CONFLICT(product_code) DO UPDATE SET is_active=1""")
        self.assertEqual(S.offer_codes(self.conn, "CUS-SELLER"), [])
        self.assertEqual(E.from_research(
            self.conn, "CUS-SELLER", "fictionalpe.example"
        )["application_fit_products"], [])
        # A confirmed mixed chemicals business stays eligible for supplier
        # ranking even if it also happens to sell industrial machines.
        self.conn.execute(
            "UPDATE customers SET notes=notes||' We supply polymer additives.' "
            "WHERE id='CUS-SELLER'")
        self.assertIn("AO-1010", S.offer_codes(self.conn, "CUS-SELLER"))

if __name__=='__main__':
    unittest.main()
