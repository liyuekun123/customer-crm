"""Synthetic customer fixtures for Lanjing company country admission."""
import sqlite3
import tempfile
import unittest
import db
import lanjing_country_only_policy as P
import lanjing_open_customer_guard as GUARD


class CountryOnlyOwnerPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="country-only-synthetic-")
        self.addCleanup(self.tmp.cleanup)
        self.conn=db.get_conn(self.tmp.name+"/lanjing.db")
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        GUARD.install(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
             lanjing_customer_id TEXT PRIMARY KEY,
             legacy_customer_id TEXT UNIQUE)""")
        for cid,name,country,domain,status,excluded,reason in (
            ("CUS-KR","Historical Korean Business","韩国","retained-korean.invalid",
             "待人工审核",1,P.MIGRATION_REASON),
            ("CUS-MX","Synthetic Plastics Mexico","墨西哥","synthetic-mexico.invalid",
             "待人工审核",1,P.MIGRATION_REASON),
            ("CUS-MX-MAIN","Synthetic Plastics Mexico","墨西哥","synthetic-mexico.invalid",
             "已发邮件",0,None),
            ("CUS-IT","Synthetic Italy","意大利","synthetic-italy.invalid",
             "待人工审核",1,P.MIGRATION_REASON),
            ("CUS-IT-MAIN","Synthetic Italy","意大利","synthetic-italy.invalid",
             "待开发",0,None),
            ("CUS-CN","Synthetic China","中国","chinese.invalid","暂停",0,None),
            ("CUS-RU","Synthetic Russia","俄罗斯","russian.invalid","待人工审核",
             1,P.MIGRATION_REASON),
            ("CUS-IR","Synthetic Iran","伊朗","iranian.invalid","待人工审核",
             1,P.MIGRATION_REASON),
            ("CUS-UNKNOWN","Synthetic Origin TBD",None,"origin.invalid",
             "待人工审核",1,P.MIGRATION_REASON),
        ):
            self.conn.execute(
                """INSERT INTO customers(
                   id,name,norm_name,domain,country,status,excluded,
                   exclude_reason,lifecycle_state,source_ref,created_at,
                   updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'LUOKE:synthetic','2026-10-01','2026-10-01')""",
                (cid,name,"".join(c for c in name.lower() if c.isalnum()),
                 domain,country,status,excluded,reason,
                 "do_not_contact" if excluded else "prospect"),
            )
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,status,sent_at,
                subject,created_at,updated_at)
                VALUES('EML-SYN','CUS-MX-MAIN','sent','2026-10-20',
                       'Synthetic offer','2026-10-20','2026-10-20')""")
        self.conn.execute(
            "INSERT INTO lanjing_history_links VALUES('CUS-KR','CUS-LEGACY-KR')")
        self.conn.commit()

    def test_readonly_plan_matches_owner_policy_without_legacy_restrictions(self):
        before=self.conn.total_changes
        x=P.plan(self.conn)
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual([a["id"] for a in x["release"]],["CUS-KR"])
        self.assertEqual([a["id"] for a in x["country_exclude"]],["CUS-CN","CUS-IR","CUS-RU"])
        self.assertEqual({a["id"]:a["canonical_id"] for a in x["merge_aliases"]},
                         {"CUS-MX":"CUS-MX-MAIN","CUS-IT":"CUS-IT-MAIN"})
        self.assertEqual([a["id"] for a in x["unknown_country"]],["CUS-UNKNOWN"])
        self.assertTrue(P.country_blocked("CHINA"))
        self.assertTrue(P.country_blocked("中华人民共和国"))
        self.assertTrue(P.country_blocked("Russian Federation"))
        self.assertTrue(P.country_blocked("Iran"))
        self.assertFalse(P.country_blocked("韩国"))
        self.assertFalse(P.country_blocked("台湾"))

    def test_reconciliation_is_idempotent_and_never_creates_email(self):
        initial=P.reconcile(self.conn,owner_confirmed=True)
        self.conn.commit()
        self.assertEqual(initial["released"],["CUS-KR"])
        self.assertEqual(initial["excluded"],["CUS-CN","CUS-IR","CUS-RU"])
        self.assertEqual({r["id"]:r["canonical_id"] for r in initial["merged"]},
                         {"CUS-MX":"CUS-MX-MAIN","CUS-IT":"CUS-IT-MAIN"})
        self.assertEqual(initial["unknown"],["CUS-UNKNOWN"])
        released=self.conn.execute(
            "SELECT excluded,status,lifecycle_source FROM customers WHERE id='CUS-KR'"
        ).fetchone()
        self.assertEqual((released["excluded"],released["status"],released["lifecycle_source"]),
                         (0,"待开发",P.VERSION))
        self.assertEqual(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-MX'"
        ).fetchone()[0],"CUS-MX-MAIN")
        self.assertEqual(self.conn.execute(
            "SELECT excluded FROM customers WHERE id='CUS-CN'"
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM customers WHERE id='CUS-UNKNOWN'"
        ).fetchone()[0],"待背调")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0],1)
        again=P.reconcile(self.conn,owner_confirmed=True)
        self.conn.commit()
        self.assertEqual(again["released"],[])
        self.assertEqual(again["excluded"],[])
        self.assertEqual(again["merged"],[])
        self.assertEqual(again["unknown"],[])

    def test_explicit_lanjing_country_block_is_not_released(self):
        # The open-account guard forbids manual SQL exclusion without a
        # one-time human approval; exercise the authorized path instead.
        P.reconcile(self.conn,owner_confirmed=True)
        self.conn.commit()
        planned=P.plan(self.conn)
        self.assertNotIn("CUS-CN",[x["id"] for x in planned["country_exclude"]])
        self.assertNotIn("CUS-CN",[x["id"] for x in planned["release"]])

    def test_background_cannot_apply_country_policy(self):
        with self.assertRaises(PermissionError):
            P.reconcile(self.conn)
        with self.assertRaises(PermissionError):
            P.reconcile(self.conn,actor="orchestrator_background",
                        owner_confirmed=True)
        self.assertEqual(self.conn.execute(
            "SELECT excluded FROM customers WHERE id='CUS-CN'").fetchone()[0],0)

    def test_open_account_exclusion_requires_single_use_human_grant(self):
        P.reconcile(self.conn,owner_confirmed=True)
        self.conn.commit()
        approval=self.conn.execute(
            "SELECT actor,consumed_at FROM lanjing_human_account_decisions "
            "WHERE customer_id='CUS-CN'").fetchone()
        self.assertEqual(approval["actor"],"human_authenticated")
        self.assertIsNotNone(approval["consumed_at"])
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "UPDATE customers SET excluded=0 WHERE id='CUS-CN'")
            self.conn.execute(
                "UPDATE customers SET excluded=1 WHERE id='CUS-CN'")


if __name__=="__main__":
    unittest.main()
