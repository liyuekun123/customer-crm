"""Isolated regression: open-account DB protection + retained remediation planning.

No real CRM state, customer research, external searches or sends.
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import db
import lanjing_open_customer_guard as GUARD
import lanjing_existing_remediation_service as REM

class OwnerOpenGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="owner-open-guard-")
        self.addCleanup(self.tmp.cleanup)
        self.db=Path(self.tmp.name)/"fixture.db"
        self.conn=db.get_conn(str(self.db))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        GUARD.install(self.conn)
        for id,country,status,excluded in [
             ("CUS-9001","印度","待开发",0),
             ("CUS-9002",None,"待背调",0),
             ("CUS-9003","伊朗","待人工审核",1),
             ("CUS-9004","德国","待开发",0),
        ]:
            self.conn.execute(
                """INSERT INTO customers
                  (id,name,country,status,excluded,created_at,updated_at)
                  VALUES(?,?,?,?,?,'2026-10-27','2026-10-27')""",
                (id,"Dummy "+id,country,status,excluded))
        self.conn.execute("""INSERT INTO contacts
           (id,customer_id,email,verify_result,is_do_not_send)
           VALUES('CON-B','CUS-9004','old@example.invalid','退信',1)""")
        self.conn.commit()

    def test_raw_sql_automation_cannot_exclude_or_close_open_customer(self):
        for sql in [
            "UPDATE customers SET excluded=1 WHERE id='CUS-9001'",
            "UPDATE customers SET merged_into='CUS-9004' WHERE id='CUS-9001'",
            "UPDATE customers SET status='不再开发' WHERE id='CUS-9001'",
            "UPDATE customers SET lifecycle_state='do_not_contact' WHERE id='CUS-9001'",
            "DELETE FROM customers WHERE id='CUS-9001'",
        ]:
            with self.subTest(sql=sql):
                with self.assertRaises(sqlite3.DatabaseError):self.conn.execute(sql)
                self.conn.rollback()
        self.assertEqual(self.conn.execute(
            "SELECT excluded FROM customers WHERE id='CUS-9001'").fetchone()[0],0)

    def test_manual_closure_and_merge_require_single_use_approval(self):
        token=GUARD.approve_human(self.conn,"CUS-9001","close",
                                  actor="web",reason="Confirmed by owner")
        self.conn.execute("UPDATE customers SET status='不再开发' WHERE id='CUS-9001'")
        GUARD.consume(self.conn,token)
        self.conn.commit()
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("UPDATE customers SET excluded=1 WHERE id='CUS-9001'")
        self.conn.rollback()
        token=GUARD.approve_human(self.conn,"CUS-9004","merge",actor="web",reason="Explicit same entity")
        self.conn.execute("UPDATE customers SET merged_into='CUS-9001',excluded=1 WHERE id='CUS-9004'")
        GUARD.consume(self.conn,token)
        self.conn.commit()
        self.assertEqual(self.conn.execute(
            "SELECT merged_into FROM customers WHERE id='CUS-9004'").fetchone()[0],"CUS-9001")

    def test_crm_research_task_plan_is_internal_only_and_idempotent(self):
        with patch.object(REM,"_history_bounce_customers",return_value=set()):
            view=REM.plan(self.conn,apply=False)
            self.assertEqual({x["kind"] for x in view["candidates"]},
                             {REM.CONTACT})
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],0)
            result=REM.plan(self.conn,apply=True)
            self.assertEqual(result["created_count"],2)
            self.assertEqual(REM.plan(self.conn,apply=True)["created_count"],0)
        tasks=self.conn.execute("SELECT task_type,is_send,auto_policy,status FROM tasks").fetchall()
        self.assertEqual(len(tasks),2)
        self.assertTrue(all(x["is_send"]==0 and x["auto_policy"]=="human_review" and x["status"]=="open"
                            for x in tasks))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_lifecycle_projection_cannot_close_open_customer(self):
        import customer_lifecycle_service as CLS
        with patch.object(CLS,"classify_customer",return_value={
            "state":"do_not_contact","reason":"automatic_inferred_dnc","customer_id":"CUS-9001"
        }):
            output=CLS.reconcile_customer(self.conn,"CUS-9001")
        self.assertFalse(output["changed"])
        self.assertTrue(output["needs_human_closure_approval"])
        self.assertNotEqual(self.conn.execute(
            "SELECT lifecycle_state FROM customers WHERE id='CUS-9001'").fetchone()[0],
            "do_not_contact")

    def test_worker_consumes_existing_tasks_without_external_send_or_country_guess(self):
        def open_fixture():
            c=sqlite3.connect(self.db)
            c.row_factory=sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            return c
        search=lambda _query,**_kwargs:[
            {"url":"https://official.example/contact","title":"Dummy CUS-9002",
             "description":"General company website, location unverified"}
        ]
        with patch.object(REM,"_history_bounce_customers",return_value=set()), \
             patch.object(REM.SCOPE,"active_company",return_value="LANJING"), \
             patch.object(REM,"get_conn",side_effect=open_fixture):
            result=REM.run_batch(limit=2,searcher=search)
        self.assertTrue(result["ok"])
        self.assertEqual(result["processed"],2)
        self.assertFalse(result["sent"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE last_worker_at IS NOT NULL "
            "AND task_type LIKE 'lanjing_existing_%'").fetchone()[0],2)
        self.assertIsNone(self.conn.execute(
            "SELECT country FROM customers WHERE id='CUS-9002'").fetchone()[0])

    def test_legacy_no_bounce_is_not_misclassified_as_permanent_bounce(self):
        self.assertFalse(REM._documented_failed_address("成功发送，无退信；没有回复"))
        self.assertFalse(REM._documented_failed_address("sent successfully, no bounce"))
        self.assertTrue(REM._documented_failed_address("permanent bounce 550 5.1.1 user unknown"))
        self.assertTrue(REM._documented_failed_address("域名无MX，邮件不可用"))

    def test_search_does_not_fake_country_from_snippet_or_name(self):
        customer={"name":"Faux Component Company","domain":""}
        result=REM._research_public_company(customer,searcher=lambda *_a,**_k:[
            {"url":"https://sample.example/info","description":"Mexico based company","title":"Faux Component Company"}])
        self.assertEqual(result["status"],"needs_official_country_confirmation")
        self.assertNotIn("country",result)
        self.assertTrue(result["evidence"])

if __name__=="__main__":
    unittest.main()
