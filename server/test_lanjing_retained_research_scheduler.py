"""Isolated scheduler and first-party product-evidence regression. No real search."""
import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import lanjing_retained_task_scheduler as S
import lanjing_retained_product_evidence as P

class RetainedSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.conn=db.get_conn(str(Path(self.temp.name)/"crm.sqlite"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        for id in ("CUS-A","CUS-B","CUS-C"):
            self.conn.execute(
               "INSERT INTO customers(id,name,domain,country,status,excluded,created_at,updated_at) "
               "VALUES(?,?,?,'Germany','待开发',0,'2026-10-27','2026-10-27')",
               (id,"Dummy "+id,id.lower()+".example"))
        for id,cid,kind in (
                ("TSK-A","CUS-A","lanjing_existing_contact_replacement"),
                ("TSK-B","CUS-B","lanjing_existing_contact_replacement"),
                ("TSK-C","CUS-C","lanjing_existing_country_research")):
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,task_type,due_date,
                   kind,priority,status,is_send,processing_state,created_at,updated_at)
                   VALUES(?,?,?,'2026-10-25 09:00:00',
                          'action','A','open',0,'research_due','now','now')""",
                (id,cid,kind))
        self.conn.commit()
        self.current=dt.datetime(2026,10,27,11)

    def test_prioritizes_quote_signal_and_prevents_lane_starvation(self):
        rows=S.choose(self.conn,now=self.current,limit=2,
            history_signals={"CUS-B":390,"CUS-A":0,"CUS-C":200})
        self.assertEqual(rows[0]["customer_id"],"CUS-B")
        self.assertEqual(rows[1]["task_type"],"lanjing_existing_contact_replacement")

    def test_only_due_tasks_and_backoff_eligible(self):
        self.conn.execute("UPDATE tasks SET due_date='2026-10-29 09:00:00' WHERE id='TSK-B'")
        self.conn.commit()
        rows=S.choose(self.conn,now=self.current,limit=2,history_signals={"CUS-B":500})
        self.assertEqual(len(rows),1)
        self.assertFalse(any(x["customer_id"]=="CUS-B" for x in rows))

    def test_no_fixed_daily_task_cap_but_history_remains_auditable(self):
        with patch.dict("os.environ",{"CRM_LANJING_RETAINED_DAILY_MAX":"999"}):
            self.assertIsNone(S.daily_max())
        with patch.dict("os.environ",{"CRM_LANJING_RETAINED_DAILY_MAX":"garbage"}):
            self.assertIsNone(S.daily_max())
        self.conn.execute("UPDATE tasks SET last_worker_at='2026-10-27 11:00:00' WHERE id='TSK-A'")
        self.assertEqual(S.used_today(self.conn,"2026-10-27 14:00:00"),1)

    def test_already_contacted_account_comes_before_cold_research(self):
        self.conn.execute("UPDATE customers SET status='已回复' WHERE id='CUS-B'")
        self.conn.commit()
        rows=S.choose(self.conn,now=self.current,limit=2,
                      history_signals={"CUS-A":0,"CUS-B":0,"CUS-C":0})
        self.assertEqual(rows[0]["customer_id"],"CUS-B")

    def test_product_name_is_not_top_research_priority(self):
        self.conn.execute("UPDATE customers SET name='Irganox 1010' WHERE id='CUS-A'")
        self.conn.commit()
        rows=S.choose(self.conn,now=self.current,limit=3,history_signals={})
        self.assertEqual(rows[-1]['customer_id'],'CUS-A')


class RetainedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.conn=db.get_conn(str(Path(self.temp.name)/"crm.sqlite"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO customers(id,name,domain,status,created_at,updated_at) "
            "VALUES('CUS-FAKE','Synthetic Polymer','polymer.example','待开发','now','now')")
        self.conn.execute("DELETE FROM discovery_products")
        self.conn.execute(
            "INSERT INTO discovery_products(product_code,category,exact_keywords_json,"
            "generic_keywords_json,application_keywords_json,negative_keywords_json,is_active) "
            "VALUES('AO-168','Antioxidant',?, ?, ?, ?,1)",
            ('["AO-168","antioxidant 168"]','["polymer antioxidant"]',
             '["polypropylene","masterbatch"]','["food antioxidant"]'))
        self.customer={"id":"CUS-FAKE","domain":"polymer.example"}

    def test_exact_grade_mention_requires_first_party_and_not_purchase(self):
        ev=P.evaluate(self.conn,self.customer,[{"source_url":"https://polymer.example/products",
            "excerpt":"Our additives include AO-168 for polymer manufacturing and polypropylene processing."}])
        grade=[x for x in ev if x["product_code"]=="AO-168"]
        self.assertTrue(grade)
        self.assertEqual(grade[0]["confidence"],"direct_mention_not_purchase")
        r=P.persist(self.conn,self.customer,ev)
        self.assertGreater(r["new"],0)
        self.assertEqual(P.persist(self.conn,self.customer,ev)["new"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_generic_application_never_infers_specific_sku(self):
        ev=P.evaluate(self.conn,self.customer,[{"source_url":"https://polymer.example/about",
            "excerpt":"Our polymer antioxidant products for polypropylene and masterbatch applications."}])
        self.assertTrue(ev)
        self.assertTrue(all(x["product_code"] is None for x in ev))

    def test_negative_and_directory_pages_ignored(self):
        pages=[
            {"source_url":"https://directory.example/firm",
             "excerpt":"AO-168 polymer antioxidant for masterbatch"},
            {"source_url":"https://polymer.example/other",
             "excerpt":"Food antioxidant, polymer antioxidant used in polypropylene"}
        ]
        self.assertFalse(P.evaluate(self.conn,self.customer,pages))
        self.assertFalse(P.evaluate(self.conn,self.customer,[{
            "source_url":"https://polymer.example/other",
            "excerpt":"We supply AO-1688 grade only for use in industrial resin applications"}]))

if __name__=="__main__":unittest.main()
