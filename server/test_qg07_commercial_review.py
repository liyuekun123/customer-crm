import sqlite3
import unittest

import db
import qg07_commercial_review as Q


class QG07Tests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,domain,website,country,country_validation_status,
               buyer_fit,discovery_status,contact_research_attempts,
               review_priority,created_at,updated_at)
               VALUES('PRO-Q7','Polymer Fine GmbH','polymerfine.example',
                      'https://polymerfine.example','Germany','confirmed',
                      'target_buyer','discovered',1,72,?,?)""",(now,now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-Q7','PRO-Q7','website_page',
               'https://polymerfine.example/products',
               'Official polymer compounding products and applications',?)""",(now,),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,email,source_url,source_type,is_gateway,role_type,
               verification_status,created_at,updated_at)
               VALUES('CON-Q7','PRO-Q7','info@polymerfine.example',
               'https://polymerfine.example/contact','company_contact_page',
               1,'general','accepted',?,?)""",(now,now),
        )
        self.conn.commit()

    def test_readiness_and_human_review_idempotency(self):
        pre=Q.preflight(self.conn,"PRO-Q7")
        self.assertTrue(pre["category_review_ready"])
        self.assertFalse(pre["sku_purchase_proven"])
        new=Q.record(self.conn,"PRO-Q7",decision="category_worth_researching",
            review_hash=pre["review_hash"],
            note="官方原文与邮箱已核实，但还需确认实际采购需求和采购联系人。")
        self.assertTrue(new["created"])
        repeated=Q.record(self.conn,"PRO-Q7",decision="category_worth_researching",
            review_hash=pre["review_hash"],
            note="官方原文与邮箱已核实，但还需确认实际采购需求和采购联系人。")
        self.assertFalse(repeated["created"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT discovery_status FROM prospect_candidates WHERE id='PRO-Q7'"
        ).fetchone()[0],"discovered")

    def test_changed_evidence_requires_new_review(self):
        old=Q.preflight(self.conn,"PRO-Q7")
        self.conn.execute(
            "UPDATE prospect_evidence SET raw_text='Updated official business site' WHERE id='PEV-Q7'"
        )
        with self.assertRaisesRegex(ValueError,"审核依据已改变"):
            Q.record(self.conn,"PRO-Q7",decision="category_worth_researching",
                review_hash=old["review_hash"],
                note="新的官方页面内容需要重新检查，不得沿用上一版的人工商业判断。")

    def test_unmatched_contact_domain_prevents_category_review(self):
        self.conn.execute(
            "UPDATE prospect_contacts SET email='info@foreign-company.example'"
        )
        pre=Q.preflight(self.conn,"PRO-Q7")
        self.assertFalse(pre["category_review_ready"])
        with self.assertRaisesRegex(ValueError,"缺少必需官方证据"):
            Q.record(self.conn,"PRO-Q7",decision="category_worth_researching",
                review_hash=pre["review_hash"],
                note="第三方域名不能代表公司官方联系人，需要找到同域可核验邮箱。")

    def test_shared_identity_risk_blocks_seo_title_from_category_review(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET company_name='Distribuzione Materie Plastiche in Italia' WHERE id='PRO-Q7'"
        )
        pre=Q.preflight(self.conn,"PRO-Q7")
        self.assertTrue(pre["identity_repair_required"])
        self.assertFalse(pre["category_review_ready"])
        self.assertIn("企业官网主体仍需确认",pre["blockers"])

    def test_held_candidates_cannot_be_released_by_a_note(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold',contact_research_attempts=2"
        )
        pre=Q.preflight(self.conn,"PRO-Q7")
        self.assertFalse(pre["category_review_ready"])
        with self.assertRaisesRegex(ValueError,"暂停"):
            Q.record(self.conn,"PRO-Q7",decision="needs_official_contact",
                review_hash=pre["review_hash"],
                note="既有暂停和次数上限不可因为人工标签改变而再次开启自动研究。")

    def test_read_only_and_actor_guard(self):
        self.assertEqual(Q.report(self.conn)["candidate_count"],1)
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='qg07_commercial_reviews'"
        ).fetchone())
        check=Q.preflight(self.conn,"PRO-Q7")
        with self.assertRaisesRegex(ValueError,"仅允许"):
            Q.record(self.conn,"PRO-Q7",decision="category_worth_researching",
                review_hash=check["review_hash"],actor="agent",
                note="只有用户明确的人工判断才可记录，后台自动研究不能替代人工确认。")


if __name__=="__main__":
    unittest.main()
