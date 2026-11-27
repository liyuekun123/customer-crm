"""Historical product research evidence must attach to CUS, not TSK."""
import sqlite3
import unittest
import db
import lanjing_retained_product_evidence as E

class RetainedProductEvidenceIntegrity(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO customers(id,name,domain,status,created_at,updated_at) "
                          "VALUES('CUS-9000','Chemical Masterbatch','buyer.test','待开发',"
                          "'2026-10-27 10:00:00','2026-10-27 10:00:00')")
        self.conn.commit()

    def test_ordinary_food_seed_is_not_uv_grade(self):
        self.assertFalse(E._grade_mention_grounded(
            "Fresh Fruit Juice Chia and Basil Seed Milk", "SEED", "seed"))
        self.assertTrue(E._grade_mention_grounded(
            "SEED UV absorber for polymer stabilization and coatings", "SEED", "seed"))

    def test_mobile_app_is_not_flame_retardant(self):
        self.assertFalse(E._grade_mention_grounded(
            "We offer mobile App Development and cross-platform apps", "APP", "app"))
        self.assertTrue(E._grade_mention_grounded(
            "Flame Retardancy APP Ammonium Polyphosphate", "APP", "app"))

    def test_ob1_needs_brightener_context(self):
        self.assertFalse(E._grade_mention_grounded(
            "Sale of model OB-1 machinery", "OB-1", "ob-1"))
        self.assertTrue(E._grade_mention_grounded(
            "Optical Brightener OB-1 for polymer masterbatch", "OB-1", "ob-1"))

    def test_persist_maps_worker_task_customer_id_and_rejects_task_key(self):
        rows=[{"source_url":"https://buyer.test/products",
               "category":"Flame Retardant","product_code":"APP",
               "match_type":"explicit_grade_mentioned",
               "confidence":"direct_mention_not_purchase",
               "excerpt":"APP ammonium polyphosphate flame retardant."}]
        task={"id":"TSK-9999","customer_id":"CUS-9000",
              "domain":"https://buyer.test"}
        result=E.persist(self.conn,task,rows)
        self.assertEqual(result["new"],1)
        stored=self.conn.execute(
            "SELECT customer_id,source_url FROM lanjing_retained_product_evidence"
            ).fetchone()
        self.assertEqual(stored["customer_id"],"CUS-9000")
        self.assertEqual(E.persist(self.conn,task,rows)["new"],0)
        changed=[{**rows[0],"excerpt":
                  "Updated specification APP ammonium polyphosphate, flame retardant for plastics."}]
        self.assertEqual(E.persist(self.conn,task,changed)["updated"],1)
        self.assertEqual(E.persist(self.conn,task,changed)["updated"],0)
        self.assertIn("Updated specification",self.conn.execute(
            "SELECT excerpt FROM lanjing_retained_product_evidence").fetchone()[0])
        # Do not trust a task-provided domain or store an ungrounded APP.
        self.assertEqual(E.persist(self.conn,{**task,"domain":"attacker.test"},[
            {**rows[0],"source_url":"https://attacker.test/products"}])["new"],0)
        self.assertEqual(E.persist(self.conn,task,[
            {**rows[0],"source_url":"https://buyer.test/software",
             "excerpt":"Download our APP for mobile notifications."}])["review_signals"],0)
        with self.assertRaisesRegex(ValueError,"customer ID"):
            E.persist(self.conn,{"id":"TSK-9999",
                                 "domain":"buyer.test"},rows)

if __name__=="__main__":
    unittest.main()
