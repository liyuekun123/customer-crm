"""Synthetic terminal-test history: no production CRM writes or sending."""
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import router_email as ROUTER
import multi_sales_original_views_m631 as PERSONAL
import email_terminal_review_policy as TERMINAL


class TerminalFailureHistoryTests(unittest.TestCase):
    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix="terminal-test-history-",suffix=".db")
        os.close(f)
        self.addCleanup(lambda: os.path.exists(self.path) and os.unlink(self.path))
        with db.get_conn(self.path) as c:
            db.init_db(c)
            for cid,name in (("CUS-TEST","test"),("CUS-PROD","Real Polymer Buyer")):
                c.execute(
                    "INSERT INTO customers(id,name,status,owner_user_id) VALUES(?,?,'active','usr_alex')",
                    (cid,name),
                )
            c.execute("""INSERT OR IGNORE INTO crm_users(
                id,username,display_name,role,status)
                VALUES('usr_iris','synthetic-iris','Test Iris','sales','active')""")
            c.execute("""INSERT INTO customers(id,name,status,owner_user_id)
                         VALUES('CUS-IRIS','test','active','usr_iris')""")
            for index in range(26):
                self.add(c,"EML-TEST-%02d"%index,"CUS-TEST",
                         "CRM 4193 End-to-End Test #5 — Scheduled Delivery Verification")
            self.add(c,"EML-IRIS-TEST","CUS-IRIS",
                     "CRM 4193 End-to-End Test #5 — Scheduled Delivery Verification",
                     owner="usr_iris")
            self.add(c,"EML-PROD","CUS-PROD",
                     "Normal commercial follow-up")
            self.add(c,"EML-UNCERTAIN","CUS-TEST",
                     "CRM 4193 End-to-End Test #5 — Scheduled Delivery Verification",
                     status="delivery_unconfirmed")
            self.add(c,"EML-AMBIG","CUS-TEST",
                     "CRM 4193 End-to-End Test #5 — Scheduled Delivery Verification",
                     mid="<possible-submit@synthetic.example>")
            self.add(c,"EML-DIFFERENT","CUS-TEST",
                     "Supplier communication",
                     )
            c.commit()

    @staticmethod
    def add(c,eid,cid,subject,*,owner="usr_alex",status="failed",mid=None):
        c.execute("""INSERT INTO email_outbox(
            id,customer_id,status,approval_status,sales_owner_user_id,
            subject,to_addr,body_text,needs_attention,
            smtp_status,delivery_status,sent_at,smtp_message_id,
            error,created_at,updated_at)
            VALUES(?,?,'failed','approved',?,?,?,?,?,
                   'preflight_refused','blocked_before_smtp',NULL,?,
                   'Synthetic preflight failure','2026-11-09','2026-11-09')"""
            .replace("'failed','approved'","?,'approved'"),
            (eid,cid,status,owner,subject,"buyer@synthetic.example",
             "Synthetic, no mail sent",1,mid))
        # Even though the status differs, the conservative classifier never
        # archives a delivery-unknown record.

    def open(self):
        return db.get_conn(self.path)

    def test_bounded_history_and_employee_scope(self):
        with self.open() as c:
            al=TERMINAL.history(c,"e.sales_owner_user_id=?",("usr_alex",))
            ir=TERMINAL.history(c,"e.sales_owner_user_id=?",("usr_iris",))
        self.assertEqual(al["total"],26)
        self.assertEqual(len(al["items"]),TERMINAL.HISTORY_LIMIT)
        self.assertEqual(ir["total"],1)
        self.assertEqual([x["id"] for x in ir["items"]],["EML-IRIS-TEST"])
        self.assertNotIn("EML-PROD",[x["id"] for x in al["items"]])

    def test_router_main_queue_keeps_real_failures_and_uncertainty(self):
        with (patch.object(ROUTER,"get_conn",side_effect=self.open),
              patch.object(ROUTER,"_email_review_scope_sql",
                           return_value=("e.sales_owner_user_id=?",("usr_alex",))),
              patch.object(ROUTER,"_decode_approval_row",
                           side_effect=lambda row,conn:dict(row)),
              patch.dict(os.environ,{
                  "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"0",
                  "LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED":"0",
              })):
            data=ROUTER.list_email_approvals(sent_history_limit=0,request=None)
        visible={x["id"] for x in data["items"]}
        self.assertEqual(visible,{"EML-PROD","EML-UNCERTAIN",
                                  "EML-AMBIG","EML-DIFFERENT"})
        self.assertEqual(data["counts"]["failed"],3)
        self.assertEqual(data["terminal_failure_history"]["total"],26)
        self.assertEqual(len(data["terminal_failure_history"]["items"]),20)
        self.assertEqual(data["counts"]["attention"],4)

    def test_personal_adapter_uses_same_owner_scoped_policy(self):
        with (self.open() as c,
              patch.object(PERSONAL,"_verified"),
              patch.object(PERSONAL.PRIVATE,"email_row",
                           return_value=("e.sales_owner_user_id=?",("usr_alex",)))):
            data=PERSONAL.approvals(c,"usr_alex",sent_history_limit=0)
        visible={x["id"] for x in data["items"]}
        self.assertEqual(visible,{"EML-PROD","EML-UNCERTAIN",
                                  "EML-AMBIG","EML-DIFFERENT"})
        self.assertEqual(data["counts"]["attention"],4)
        self.assertEqual(data["terminal_failure_history"]["total"],26)


if __name__=="__main__":
    unittest.main()
