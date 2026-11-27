import os
import tempfile
import unittest
from pathlib import Path

import db
import commercial_progress_projector as CPP
import opportunity_service as OPS
import opportunity_task_service as OTS


class CommercialProgressProjectorTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="commercial-projector-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        for code, name, aliases in [
            ("AO-1010", "Antioxidant 1010", "1010"),
            ("AO-168", "Antioxidant 168", "168"),
            ("BP-12", "BP-12（UV-531）", "UV-531"),
            ("UV-234", "UV-234", ""),
            ("UV-P", "UV-P", ""),
            ("HALS-944", "HALS-944", ""),
            ("HALS-770", "HALS-770", ""),
        ]:
            self.conn.execute(
                "INSERT INTO products(code,name,aliases,category,source) VALUES(?,?,?,?,?)",
                (code, name, aliases, "test", "test"),
            )
        for cid, status in [
            ("CUS-Q", "已回复"),
            ("CUS-H", "已回复"),
            ("CUS-B", "已回复"),
            ("CUS-S", "样品/报价中"),
            ("CUS-T", "已回复"),
            ("CUS-N", "已回复"),
        ]:
            self.conn.execute(
                """INSERT INTO customers(id,name,status,country,priority,excluded,created_at,updated_at)
                   VALUES(?,?,?,'Testland','A',0,?,?)""",
                (cid, cid, status, now, now),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def event(self, eid, cid, body, direction="out"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,subject,body,
                 occurred_at_bj,created_at,source
               ) VALUES(?,?, 'email', ?, '跟进', 'test', ?, ?, ?, 'test')""",
            (eid, cid, direction, body, now, now),
        )
        self.conn.commit()

    def sample_task(self, tid, cid, opp_id, sent_event_id=None):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,opportunity_id,action,status,task_type,note,
                 sent_event_id,created_at,updated_at
               ) VALUES(?,?,?,'样品商业执行','open','opportunity_prepare_quote_sample',?,?,?,?)""",
            (
                tid, cid, opp_id,
                "\n".join([
                    "【V3 Opportunity Task v1】",
                    f"opportunity_id={opp_id}",
                    "commercial_work=sample",
                    "commercial_execution_kind=execution",
                    "commercial_products=AO-1010",
                    "commercial_questions=sample_quantity",
                ]),
                sent_event_id, now, now,
            ),
        )
        self.conn.commit()

    def test_explicit_sent_quote_creates_quote_sample_and_alias_is_canonical(self):
        self.event(
            "EVT-Q", "CUS-Q",
            "AO-1010: USD 2.95/kg\nUV-531: USD 7.00/kg\nIncoterm: CIF Genova",
        )
        out = CPP.project_event(self.conn, "EVT-Q")
        self.assertEqual(out["quotes_created"], 2)
        rows = self.conn.execute(
            "SELECT product_code,price,incoterm,destination FROM quotes ORDER BY product_code"
        ).fetchall()
        self.assertEqual([r["product_code"] for r in rows], ["AO-1010", "BP-12"])
        self.assertTrue(all(r["incoterm"] == "CIF" for r in rows))
        self.assertTrue(all(r["destination"] == "Genova" for r in rows))
        opp = self.conn.execute(
            "SELECT stage FROM sales_opportunities WHERE customer_id='CUS-Q'"
        ).fetchone()
        self.assertEqual(opp["stage"], "quote_sample")

        again = CPP.project_event(self.conn, "EVT-Q")
        self.assertEqual(again["quotes_created"], 0)
        self.assertEqual(again["quotes_reused"], 2)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0], 2
        )

    def test_chemvera_form_suffixed_prices_are_real_quote_facts(self):
        body = (
            "Dear Rajesh Modak,\n"
            "Thank you for your inquiry. Please see our FOB Qingdao offer below for your reference:\n"
            "UV-234 powder: USD 13.00/kg\n"
            "UV-P powder: USD 12.30/kg\n"
            "HALS-944 granule: USD 8.95/kg\n"
            "HALS-770 powder: USD 4.65/kg\n"
            "\n------------------ Original Message ------------------\n"
            "UV-234 powder: USD 5.00/kg\n"
        )
        self.event("EVT-CHEMVERA", "CUS-Q", body)
        self.assertEqual(CPP.canonical_product(self.conn, "UV-234 powder"), "UV-234")
        self.assertIsNone(CPP.canonical_product(self.conn, "UV-234 powder mystery additive"))
        result=CPP.project_event(self.conn,"EVT-CHEMVERA")
        self.assertEqual(result["quotes_created"],4)
        rows=[dict(r) for r in self.conn.execute(
            "SELECT product_code,product_name,price,unit,incoterm,destination,note,event_id FROM quotes ORDER BY product_code"
        )]
        self.assertEqual({r["product_code"]:r["price"] for r in rows},{
            "UV-234":13.00,"UV-P":12.30,"HALS-944":8.95,"HALS-770":4.65})
        for row in rows:
            self.assertEqual(row["unit"],"kg")
            self.assertEqual(row["incoterm"],"FOB")
            self.assertEqual(row["destination"],"Qingdao")
            self.assertEqual(row["event_id"],"EVT-CHEMVERA")
            self.assertIn("原始行：",row["note"])
        again=CPP.project_event(self.conn,"EVT-CHEMVERA")
        self.assertEqual(again["quotes_created"],0)
        self.assertEqual(again["quotes_reused"],4)

    def test_quantity_qualified_fob_quote_enters_ledger_without_losing_quantity(self):
        # Reproduces the historical v3 parser failure with fake customer data.
        body = (
            "Dear Buyer,\n"
            "Thank you for your inquiry. Our FOB Qingdao offer is:\n"
            "HALS-770 powder - 1 FCL: USD 4.55/kg\n"
            "HALS-944 powder - 3 MT: USD 9.40/kg\n"
        )
        self.event("EVT-QTY", "CUS-Q", body)
        result = CPP.project_event(self.conn, "EVT-QTY")
        self.assertEqual(result["quotes_created"], 2)
        rows = [dict(r) for r in self.conn.execute(
            "SELECT product_code,product_name,price,qty,unit,incoterm,destination "
            "FROM quotes WHERE event_id='EVT-QTY' ORDER BY product_code"
        )]
        self.assertEqual(rows, [
            {"product_code": "HALS-770", "product_name": "HALS-770 powder",
             "price": 4.55, "qty": "1 FCL", "unit": "kg",
             "incoterm": "FOB", "destination": "Qingdao"},
            {"product_code": "HALS-944", "product_name": "HALS-944 powder",
             "price": 9.40, "qty": "3 MT", "unit": "kg",
             "incoterm": "FOB", "destination": "Qingdao"},
        ])
        self.assertEqual(CPP.project_event(self.conn, "EVT-QTY")["quotes_reused"], 2)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM quotes WHERE event_id='EVT-QTY'"
        ).fetchone()[0], 2)

    def test_same_grade_price_different_quoted_quantities_are_distinct(self):
        self.event(
            "EVT-QTY-TIERS", "CUS-Q",
            "Incoterm: FOB Qingdao\n"
            "HALS-770 powder - 1 FCL: USD 4.55/kg\n"
            "HALS-770 powder - 3 MT: USD 4.55/kg\n",
        )
        result = CPP.project_event(self.conn, "EVT-QTY-TIERS")
        self.assertEqual(result["quotes_created"], 2)
        self.assertEqual({
            r["qty"] for r in self.conn.execute(
                "SELECT qty FROM quotes WHERE event_id='EVT-QTY-TIERS'"
            )
        }, {"1 FCL", "3 MT"})
        self.assertEqual(CPP.project_event(
            self.conn, "EVT-QTY-TIERS")["quotes_reused"], 2)

    def test_sent_table_quote_enters_followup_with_approval_and_no_duplicates(self):
        # Synthetic CRM-editor quotation: no real customers, SMTP or Provider.
        body = (
            "Product / physical form | Trade term | Price\n"
            "AO-168 powder | FOB Qingdao: USD 3.20/kg\n"
            "AO-168 powder | CIF Genova, Italy: USD 3.37/kg\n"
            "AO-1010 powder | FOB Qingdao | USD 3.00/kg\n"
            "AO-1010 granules | CIF Genova, Italy: USD 3.47/kg\n"
            "\n------------------ Original Message ------------------\n"
            "AO-1010: USD 1.00/kg\n"
        )
        self.event("EVT-TABLE", "CUS-Q", body)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,
                                     verify_result,is_do_not_send)
               VALUES('CON-TABLE','CUS-Q','Purchasing Team','Purchasing',
                      'buyer@example.test','通过',0)"""
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,email,
                                     verify_result,is_do_not_send)
               VALUES('CON-0001','CUS-Q','','','info@example.test','待核验',0)"""
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,crm_event_id,status,to_addr,
                 smtp_status,delivery_status,sent_at,created_at,updated_at)
               VALUES('EML-TABLE','CUS-Q','EVT-TABLE','sent','buyer@example.test',
                      'sent','smtp_accepted_all',?,?,?)""", (now,now,now),
        )
        self.conn.commit()
        first = CPP.project_event(self.conn, "EVT-TABLE")
        self.assertEqual(first["quotes_created"], 4)
        rows = [dict(r) for r in self.conn.execute(
            "SELECT product_code,price,incoterm,destination FROM quotes ORDER BY id"
        )]
        self.assertEqual({(r["product_code"],r["incoterm"],r["price"]) for r in rows}, {
            ("AO-168","FOB",3.20), ("AO-168","CIF",3.37),
            ("AO-1010","FOB",3.00), ("AO-1010","CIF",3.47),
        })
        self.assertEqual(OPS.next_best_action(
            self.conn, first["opportunity_id"]
        )["action"], "follow_quote_sample")
        task = OTS.materialize_opportunity(
            self.conn, first["opportunity_id"], actor="test")
        self.assertTrue(task["created"])
        saved = self.conn.execute(
            "SELECT task_type,requires_approval,is_send,note FROM tasks WHERE id=?",
            (task["task_id"],),
        ).fetchone()
        self.assertEqual(saved["task_type"],"opportunity_follow_quote_sample")
        self.assertEqual((saved["requires_approval"],saved["is_send"]),(1,1))
        self.assertIn("communication_contact_id=CON-TABLE",saved["note"])
        self.assertEqual(CPP.project_event(self.conn,"EVT-TABLE")["quotes_reused"],4)
        self.assertEqual(OTS.materialize_opportunity(
            self.conn, first["opportunity_id"], actor="test"
        )["status"],"reused")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-Q'"
        ).fetchone()[0],1)

    def test_v2_scanned_table_quote_is_reprocessed_on_upgrade(self):
        self.event("EVT-TABLE-OLD","CUS-Q","AO-1010 powder | FOB Qingdao: USD 3.00/kg")
        CPP._record(self.conn,"event_scan","EVT-TABLE-OLD",CPP.VERSION,"CUS-Q",
                    {"reason":"no_explicit_quote","parser_version":"known-product-form-v2"},
                    state="no_evidence")
        self.conn.commit()
        first = CPP.run_once(self.conn,limit=100)
        self.assertEqual(first["quote_rows_created"],1)
        second = CPP.run_once(self.conn,limit=100)
        self.assertEqual(second["quote_rows_created"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM quotes WHERE event_id='EVT-TABLE-OLD'"
        ).fetchone()[0],1)

    def test_v3_false_no_evidence_is_reprojected_once_without_rescanning_plain_mail(self):
        self.event("EVT-QTY-OLD", "CUS-Q",
                   "Our FOB Qingdao offer is:\nHALS-944 powder - 3 MT: USD 9.40/kg")
        self.event("EVT-NONPRICE-OLD", "CUS-H", "Thanks for the update.")
        for eid, cid in (("EVT-QTY-OLD", "CUS-Q"), ("EVT-NONPRICE-OLD", "CUS-H")):
            CPP._record(self.conn, "event_scan", eid, CPP.VERSION, cid,
                        {"reason": "no_explicit_quote", "parser_version": "known-product-form-v3"},
                        state="no_evidence")
        self.conn.commit()
        first = CPP.run_once(self.conn, limit=100)
        self.assertEqual(first["events_checked"], 1)
        self.assertEqual(first["quote_rows_created"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT qty FROM quotes WHERE event_id='EVT-QTY-OLD'"
        ).fetchone()["qty"], "3 MT")
        second = CPP.run_once(self.conn, limit=100)
        self.assertEqual(second["events_checked"], 0)
        self.assertEqual(second["quote_rows_created"], 0)

    def test_legacy_no_evidence_is_rechecked_once_on_parser_upgrade(self):
        self.event("EVT-LEGACY","CUS-Q","UV-234 powder: USD 13.00/kg")
        CPP._record(self.conn,"event_scan","EVT-LEGACY",CPP.VERSION,"CUS-Q",
                    {"reason":"no_explicit_quote"},state="no_evidence")
        self.conn.commit()
        first=CPP.run_once(self.conn,limit=100)
        self.assertEqual(first["quote_rows_created"],1)
        fact=self.conn.execute(
            "SELECT payload_json,status FROM commercial_projection_facts "
            "WHERE source_kind='event_scan' AND source_id='EVT-LEGACY'"
        ).fetchone()
        self.assertEqual(fact["status"],"projected")
        second=CPP.run_once(self.conn,limit=100)
        self.assertEqual(second["quote_rows_created"],0)
        self.assertEqual(second["events_checked"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0],1)

    def test_unmatched_or_blank_form_qualified_quote_is_not_recorded(self):
        self.event("EVT-MISSING","CUS-B",
                   "UV-234 powder: USD ___/kg\nUNKNOWN-432 granule: USD 4.22/kg")
        result=CPP.project_event(self.conn,"EVT-MISSING")
        self.assertEqual(result["quotes_created"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM quotes").fetchone()[0],0)

    def test_quoted_original_message_is_never_reimported(self):
        self.event(
            "EVT-H", "CUS-H",
            "Thanks, noted.\n\n------------------ Original Message ------------------\n"
            "AO-1010: USD 2.95/kg FOB Qingdao",
        )
        out = CPP.project_event(self.conn, "EVT-H")
        self.assertEqual(out["quotes_created"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sales_opportunities WHERE customer_id='CUS-H'").fetchone()[0],
            0,
        )

    def test_blank_price_is_not_evidence(self):
        self.event("EVT-B", "CUS-B", "AO-1010: USD ____/kg FOB Qingdao")
        self.assertEqual(CPP.project_event(self.conn, "EVT-B")["quotes_created"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM quotes WHERE customer_id='CUS-B'").fetchone()[0],
            0,
        )

    def test_sample_quote_status_fallback_creates_only_opportunity(self):
        out = CPP.project_customer(self.conn, "CUS-S")
        self.assertTrue(out["created"])
        self.assertEqual(
            self.conn.execute("SELECT stage FROM sales_opportunities WHERE customer_id='CUS-S'").fetchone()["stage"],
            "quote_sample",
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM quotes WHERE customer_id='CUS-S'").fetchone()[0],
            0,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM opportunity_samples WHERE customer_id='CUS-S'").fetchone()[0],
            0,
        )

    def test_generic_reply_and_ordinary_task_do_not_create_opportunity(self):
        self.event("EVT-IN", "CUS-N", "Please send details.", direction="in")
        out = CPP.project_event(self.conn, "EVT-IN")
        self.assertEqual(out["reason"], "not_outbound")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,status,task_type,note,created_at,updated_at)
               VALUES('TSK-N','CUS-N','普通跟进','open','no_reply_followup','客户有回复',?,?)""",
            (now, now),
        )
        self.conn.commit()
        task_out = CPP.project_task(self.conn, "TSK-N")
        self.assertEqual(task_out["reason"], "no_structured_sample_work")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sales_opportunities WHERE customer_id='CUS-N'").fetchone()[0],
            0,
        )

    def test_structured_sample_requires_real_sent_evidence_and_never_marks_shipped(self):
        opp = OPS.create_opportunity(
            self.conn, "CUS-T", title="Sample test", stage="qualified",
            product_codes=["AO-1010"], actor="test",
        )
        self.sample_task("TSK-NOSEND", "CUS-T", opp["id"])
        no_send = CPP.project_task(self.conn, "TSK-NOSEND")
        self.assertEqual(no_send["reason"], "no_real_sent_evidence")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM opportunity_samples").fetchone()[0], 0
        )

        self.event("EVT-SENT", "CUS-T", "Sample arrangement confirmed.")
        self.sample_task("TSK-SENT", "CUS-T", opp["id"], "EVT-SENT")
        sent = CPP.project_task(self.conn, "TSK-SENT")
        self.assertTrue(sent["sample_rows"])
        sample = self.conn.execute(
            "SELECT status,tracking_no,shipped_at FROM opportunity_samples WHERE source_task_id='TSK-SENT'"
        ).fetchone()
        self.assertIn(sample["status"], {"awaiting_details", "awaiting_shipment_confirmation"})
        self.assertIsNone(sample["tracking_no"])
        self.assertIsNone(sample["shipped_at"])
        self.assertEqual(
            self.conn.execute("SELECT stage FROM sales_opportunities WHERE id=?", (opp["id"],)).fetchone()["stage"],
            "quote_sample",
        )

    def test_module_has_no_provider_dependency(self):
        source = Path(CPP.__file__).read_text(encoding="utf-8")
        self.assertNotIn("email_ai_provider", source)
        self.assertNotIn("AIP.", source)


if __name__ == "__main__":
    unittest.main()
