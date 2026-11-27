"""Owner-approved country release: exhaustive guards, no real CRM data."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import db
import lanjing_country_release_service as REL


class CountryReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="crm-country-release-")
        self.addCleanup(self.temp.cleanup)
        self.main=Path(self.temp.name)/"lanjing.db"
        self.archive=Path(self.temp.name)/"archive.db"
        self.knowledge=Path(self.temp.name)/"knowledge.db"
        self.conn=db.get_conn(str(self.main))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.executescript(
            """CREATE TABLE IF NOT EXISTS lanjing_history_links(
                  lanjing_customer_id TEXT PRIMARY KEY,
                  legacy_customer_id TEXT NOT NULL UNIQUE
               );"""
        )
        with sqlite3.connect(self.archive) as arc:
            arc.execute("CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT,exclude_reason TEXT)")
        with sqlite3.connect(self.knowledge) as k:
            k.execute("""CREATE TABLE contact_restrictions(
                customer_identity_id TEXT,severity TEXT,channel TEXT,reason TEXT)""")
        self.add_customer("CUS-9001","India / bounced email","印度")
        self.add_customer("CUS-9002","Iran","伊朗")
        self.add_customer("CUS-9003","Missing",None)
        self.add_customer("CUS-9004","Historical duplicate","墨西哥",
                          reason="已合并到 Otra Sociedad")
        self.add_customer("CUS-9005","Internal coordination","土耳其",
                          reason="终止开发：内部已有业务")
        self.add_customer("CUS-9006","UK legal block","英国")
        self.add_customer("CUS-9007","Germany / normal","德国")
        self.add_customer("CUS-9008","Russia","俄罗斯")
        with sqlite3.connect(self.knowledge) as k:
            k.execute("""INSERT INTO contact_restrictions
               VALUES('KID:CUS-9001','hard_block','email','old bounce')""")
            k.execute("""INSERT INTO contact_restrictions
               VALUES('KID:CUS-9006','hard_block','all','company DNC')""")
        self.conn.commit()

    def add_customer(self,cid,name,country,reason=None):
        legacy=cid
        self.conn.execute(
            """INSERT INTO customers(
                id,name,country,status,excluded,exclude_reason,merged_into,
                lifecycle_state,lifecycle_source,source_ref,created_at,updated_at)
               VALUES(?,?,?,'待人工审核',1,?,NULL,'do_not_contact',
                      'customer-lifecycle-v1',?,?,?)""",
            (cid,name,country,REL.MIGRATION_REASON,"LUOKE:"+legacy,
             "2026-01-01","2026-01-01"))
        self.conn.execute(
            "INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id) VALUES(?,?)",
            (cid,legacy))
        with sqlite3.connect(self.archive) as arc:
            arc.execute("INSERT INTO customers VALUES(?,?,?)",(legacy,name,reason))

    def opts(self):
        return {"archive_path":self.archive,"knowledge_path":self.knowledge}

    def test_plan_is_read_only_and_preserves_distinctions(self):
        before=self.conn.total_changes
        r=REL.plan(self.conn,**self.opts())
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual([x["id"] for x in r["release"]],["CUS-9001","CUS-9007"])
        by_id={x["id"]:x["reason"] for x in r["held"]}
        self.assertEqual(by_id["CUS-9002"],"russia_iran_country")
        self.assertEqual(by_id["CUS-9008"],"russia_iran_country")
        self.assertEqual(by_id["CUS-9003"],"country_missing")
        self.assertEqual(by_id["CUS-9004"],"explicit_historical_stop_or_unresolved_merge")
        self.assertEqual(by_id["CUS-9005"],"explicit_historical_stop_or_unresolved_merge")
        self.assertEqual(by_id["CUS-9006"],"company_wide_hard_block")

    def test_apply_is_transactional_audited_and_idempotent(self):
        out=REL.apply(self.conn,**self.opts(),actor="fixture")
        self.assertEqual(out["released_count"],2)
        for cid in out["released"]:
            x=self.conn.execute(
                "SELECT excluded,exclude_reason,status,lifecycle_state,lifecycle_source FROM customers WHERE id=?",
                (cid,)).fetchone()
            self.assertEqual((x["excluded"],x["exclude_reason"],x["status"],x["lifecycle_state"]),
                             (0,None,"待开发","prospect"))
            self.assertEqual(x["lifecycle_source"],REL.VERSION)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM lanjing_country_release_audit").fetchone()[0],2)
        r=self.conn.execute(
            "SELECT old_excluded,old_exclude_reason FROM lanjing_country_release_audit WHERE customer_id='CUS-9001'"
        ).fetchone()
        self.assertEqual(r["old_excluded"],1)
        self.assertEqual(r["old_exclude_reason"],REL.MIGRATION_REASON)
        second=REL.apply(self.conn,**self.opts(),actor="fixture")
        self.assertEqual(second["released_count"],0)
        with sqlite3.connect(self.knowledge) as k:
            self.assertEqual(k.execute("SELECT COUNT(*) FROM contact_restrictions").fetchone()[0],2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],0)

    def test_release_authorization_survives_lifecycle_worker_reprojection(self):
        REL.apply(self.conn,**self.opts(),actor="fixture")
        self.conn.execute(
            "UPDATE customers SET lifecycle_source='customer-lifecycle-v1' "
            "WHERE id='CUS-9001'")
        self.conn.commit()
        self.assertTrue(REL.has_owner_release(self.conn,"CUS-9001"))
        self.assertFalse(REL.has_owner_release(self.conn,"CUS-9002"))

    def test_new_historical_import_respects_country_and_explicit_stops(self):
        scenarios=[
            ("CUS-9001","印度",[{"severity":"hard_block","channel":"email"}],False),
            ("CUS-9002","伊朗",[],True),
            ("CUS-9003",None,[],True),
            ("CUS-9004","墨西哥",[],False),
            ("CUS-9005","土耳其",[],False),
            ("CUS-9006","英国",[{"severity":"hard_block","channel":"all"}],False),
            ("CUS-9007","德国",[],False),
            ("CUS-9008","俄罗斯",[],True),
        ]
        for cid,country,restrictions,expected in scenarios:
            with self.subTest(cid=cid):
                review=REL.new_historical_selection_needs_review(
                    {"country":country,"legacy_customer_id":cid},
                    restrictions,archive_path=self.archive)
                self.assertEqual(review,expected)

    def test_explicitly_excluded_not_migration_must_remain(self):
        self.conn.execute("UPDATE customers SET exclude_reason='客户拒绝联系' WHERE id='CUS-9007'")
        self.conn.commit()
        p=REL.plan(self.conn,**self.opts())
        self.assertNotIn("CUS-9007",[x["id"] for x in p["release"]])
        self.assertIn("not_migration_only",
                      [x["reason"] for x in p["held"] if x["id"]=="CUS-9007"])


if __name__=="__main__":
    unittest.main()
