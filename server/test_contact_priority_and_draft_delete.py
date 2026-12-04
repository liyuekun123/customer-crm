"""Tests for procurement/CEO contact priority, General Manager naming, and draft FK delete."""
from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import db as DB
import lanjing_contact_priority as PRI
import lanjing_intake_trial_service as TRIAL
import lanjing_parallel_named_contact_service as PERSON
import router_email as ROUTER


class ContactPriorityAndDraftDeleteTests(unittest.TestCase):
    def test_general_manager_title_in_name_is_recognized_as_named_management(self):
        gm = {
            "id": "CON-GM",
            "name": "Tanmay Nayak Deputy General Manager - QA",
            "role": None,
            "role_class": None,
            "email": "tnayak@ddevgroup.in",
            "email_type": "named",
        }
        self.assertTrue(PERSON._named(gm))
        self.assertEqual(PRI.classification(gm), "named_management")

        dg = {
            "id": "CON-DG",
            "name": "Mauricio Ramos Director General",
            "role": "Director General",
            "role_class": "管理层",
            "email": "mramos@example.mx",
            "email_type": "named",
        }
        self.assertTrue(PERSON._named(dg))
        self.assertEqual(PRI.classification(dg), "named_management")

        cn_mgmt = {
            "id": "CON-CN",
            "name": "Helga Lochner",
            "role": None,
            "role_class": "管理层",
            "email": "h.lochner@hl-handel.de",
            "email_type": "named",
        }
        self.assertTrue(PERSON._named(cn_mgmt))
        self.assertEqual(PRI.classification(cn_mgmt), "named_management")

        # True generic mailbox still returns False for _named
        gen = {
            "id": "CON-GEN",
            "name": "General Inquiry",
            "role": "General Contact",
            "role_class": "general",
            "email": "info@ddevgroup.in",
            "email_type": "general",
        }
        self.assertFalse(PERSON._named(gen))
        self.assertEqual(PRI.classification(gen), "general_inquiry")

    def test_named_procurement_and_ceo_beat_generic_even_across_brand_alias_domain(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        DB.init_db(conn)
        conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,source_primary)
               VALUES('CUS-YAP','Yapraksan','yapraksanmasterbatch.com','土耳其','待开发','Customer Intake'),
                     ('CUS-DDEV','DDEV PLASTIKS','ddevgroup.in','印度','待开发','Customer Intake')"""
        )
        conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,email,email_type,source,
                   verify_result,verify_note,email_mx,verified_at,is_do_not_send)
               VALUES
                 ('CON-INFO','CUS-YAP',NULL,NULL,NULL,'info@yapraksan.com','general',
                  'Agent官网研究:https://yapraksanmasterbatch.com/contact','通过','ok',1,'2026-12-01',0),
                 ('CON-BUYER','CUS-YAP','Aynur Çalışkan','Purchasing Specialist',NULL,'aynur@yapraksan.com','named',
                  'External Agent API:unverified','待核验','external_agent_unverified_needs_research',NULL,NULL,0),
                 ('CON-KOL','CUS-DDEV',NULL,NULL,NULL,'kolkata@ddevgroup.in','general',
                  'Agent官网研究:https://ddevgroup.in/','通过','ok',1,'2026-12-01',0),
                 ('CON-GM','CUS-DDEV','Tanmay Nayak Deputy General Manager - QA',NULL,NULL,'tnayak@ddevgroup.in','named',
                  'External Agent API:unverified','待核验','external_agent_unverified_needs_research',NULL,NULL,0)"""
        )
        conn.commit()
        yap = dict(conn.execute("SELECT * FROM customers WHERE id='CUS-YAP'").fetchone())
        ddev = dict(conn.execute("SELECT * FROM customers WHERE id='CUS-DDEV'").fetchone())
        self.assertEqual(TRIAL._candidate(conn, yap)["id"], "CON-BUYER")
        self.assertEqual(TRIAL._candidate(conn, ddev)["id"], "CON-GM")
        conn.close()

    def test_delete_email_draft_cleans_fk_child_rows_without_integrity_error(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        DB.init_db(conn)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lanjing_generic_draft_reviews(
                   id TEXT PRIMARY KEY,
                   email_id TEXT NOT NULL REFERENCES email_outbox(id)
               )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS personal_email_content_reviews(
                   email_id TEXT PRIMARY KEY REFERENCES email_outbox(id)
               )"""
        )
        conn.execute(
            "INSERT INTO customers(id,name,status) VALUES('CUS-DEL','Test Co','待开发')"
        )
        conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash)
               VALUES('EML-DEL','CUS-DEL','info@test.co','Subj','Body','awaiting_approval','awaiting_approval','h1')"""
        )
        conn.execute(
            "INSERT INTO lanjing_generic_draft_reviews(id,email_id) VALUES('REV-1','EML-DEL')"
        )
        conn.execute(
            "INSERT INTO personal_email_content_reviews(email_id) VALUES('EML-DEL')"
        )
        conn.commit()

        class _NoCloseConn:
            def __getattr__(self, name):
                return getattr(conn, name)
            def close(self):
                pass

        with patch.object(ROUTER, "get_conn", return_value=_NoCloseConn()):
            res = ROUTER.delete_email_draft("EML-DEL")
        self.assertTrue(res["ok"])
        self.assertIsNone(conn.execute("SELECT 1 FROM email_outbox WHERE id='EML-DEL'").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM lanjing_generic_draft_reviews WHERE email_id='EML-DEL'").fetchone())
        self.assertIsNone(conn.execute("SELECT 1 FROM personal_email_content_reviews WHERE email_id='EML-DEL'").fetchone())
        conn.close()


if __name__ == "__main__":
    unittest.main()
