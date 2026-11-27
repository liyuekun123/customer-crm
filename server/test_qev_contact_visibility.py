"""QEV result is visible against the exact CRM contact, without mutations."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import db
import queries as Q
import quickemailverification_service as QEV
import lanjing_qev_contact_recovery as RECOVERY
import multi_sales_company_shared_read as EMPLOYEE


class ContactQEVVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.TemporaryDirectory(prefix="qev_contact_visibility_")
        self.addCleanup(self.root.cleanup)
        self.path=Path(self.root.name)/"crm_test.sqlite"
        self.conn=db.get_conn(str(self.path))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        QEV.ensure_schema(self.conn)
        RECOVERY.ensure_schema(self.conn)
        self.conn.execute("""INSERT INTO customers
            (id,name,country,owner_user_id,status)
            VALUES('CUS-QEV','Fictional Polymer Japan','日本','usr_alex','待开发')""")
        self.conn.execute("""INSERT INTO customers
            (id,name,country,owner_user_id,status)
            VALUES('CUS-OTHER','Another Fictional Customer','日本',
                   'usr_alex','待开发')""")
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,name,email,verify_result,verify_note)
            VALUES('CON-INVALID','CUS-QEV','Buyer One',
                   'invalid@synthetic.example.test','通过',
                   '仅 MX 检查通过')""")
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,name,email,verify_result)
            VALUES('CON-OTHER','CUS-OTHER','Buyer Two',
                   'other@synthetic.example.test','通过')""")
        self.conn.execute("""INSERT INTO crm_qev_verifications
            (email,status,verdict,reason,safe_to_send,accept_all,disposable,
             checked_at,valid_until,attempts,updated_at)
            VALUES('invalid@synthetic.example.test','blocked','invalid',
             'rejected_email',0,0,0,'2026-11-26 14:00:00',
             '2099-12-01 00:00:00',1,'2026-11-26 14:00:00')""")
        self.conn.execute("""INSERT INTO crm_qev_api_audit
            (email,requested_at,result,reason)
            VALUES('invalid@synthetic.example.test',
                   '2026-11-26 14:00:00','blocked','rejected_email')""")
        self.conn.execute("""INSERT INTO crm_qev_mx_audit
            (email,domain,checked_at,mx_status,source,provider_skipped)
            VALUES('invalid@synthetic.example.test',
                   'synthetic.example.test',
                   '2026-11-26 13:59:55','ok','dns',0)""")
        self.conn.commit()
        self.assertEqual(RECOVERY.backfill_invalid(self.conn)["created"],1)
        self.conn.commit()

    def test_original_alex_customer_page_shows_exact_invalid_qev_status(self):
        card=Q.customer_card(self.conn,"CUS-QEV")
        contact=card["contacts"][0]
        self.assertEqual(contact["verify_result"],"通过")
        qev=contact["qev_verification"]
        self.assertEqual(qev["provider"],"QuickEmailVerification")
        self.assertEqual(qev["status"],"blocked")
        self.assertEqual(qev["verdict"],"invalid")
        self.assertEqual(qev["reason"],"rejected_email")
        self.assertFalse(qev["passed_for_ai"])
        self.assertEqual(len(qev["history"]),2)
        self.assertEqual({r["stage"] for r in qev["history"]},{"api","mx"})
        self.assertNotIn("qev_verification",
                         Q.customer_card(self.conn,"CUS-OTHER")["contacts"][0])

    def test_signed_employee_company_detail_sees_same_read_only_record(self):
        detail=EMPLOYEE.customer_detail(self.conn,"usr_alex","CUS-QEV")
        self.assertEqual(detail["relations"]["contacts"][0]
                         ["qev_verification"]["status"],"blocked")
        self.assertTrue(detail["read_only"])
        self.assertEqual(detail["can_send"],False)
        self.assertEqual(
            detail["relations"]["contact_recovery_jobs"][0]["state"],
            "pending")

    def test_employee_cannot_see_colleague_recovery_mail_history(self):
        self.conn.execute(
            """INSERT INTO crm_users(id,username,display_name,role)
               VALUES('usr_iris','synthetic_iris','Iris Test','sales')""")
        self.conn.execute(
            "UPDATE customers SET owner_user_id=? WHERE id=?",
            ("usr_iris","CUS-QEV"))
        self.conn.commit()
        detail=EMPLOYEE.customer_detail(self.conn,"usr_alex","CUS-QEV")
        self.assertEqual(detail["relations"]["contact_recovery_jobs"],[])
        self.assertEqual(detail["relations"]["contacts"][0]
                         ["qev_verification"]["status"],"blocked")

    def test_changing_address_does_not_inherit_old_invalid_verdict(self):
        self.conn.execute(
            """UPDATE contacts SET email='corrected@synthetic.example.test'
               WHERE id='CON-INVALID'""")
        self.conn.commit()
        contact=Q.customer_card(self.conn,"CUS-QEV")["contacts"][0]
        self.assertNotIn("qev_verification",contact)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM crm_qev_api_audit WHERE email=?",
            ("invalid@synthetic.example.test",)).fetchone()[0],1)

    def test_projection_is_query_only_no_api_key_or_network(self):
        self.conn.execute("PRAGMA query_only=ON")
        try:
            x=Q.customer_card(self.conn,"CUS-QEV")["contacts"][0]
            self.assertIn("qev_verification",x)
            self.assertNotIn("apikey",str(x).lower())
            self.assertNotIn("CRM_QEV_API_KEY",str(x))
        finally:
            self.conn.execute("PRAGMA query_only=OFF")

    def test_real_customer_http_handler_contains_invalid_and_history(self):
        # Exercise the same handler as the Alex browser, rather than only
        # the underlying query model (a previous UI feature regressed here).
        import app as REAL
        api=FastAPI()
        api.add_api_route("/api/customers/{cid}",REAL.get_customer,
                          methods=["GET"])
        with patch.object(REAL,"get_conn",side_effect=lambda:
                          db.get_conn(str(self.path))):
            with TestClient(api) as client:
                r=client.get("/api/customers/CUS-QEV")
        self.assertEqual(r.status_code,200,r.text[:450])
        qev=r.json()["contacts"][0]["qev_verification"]
        self.assertEqual(qev["status"],"blocked")
        self.assertEqual(len(qev["history"]),2)

    def test_employee_http_handler_exposes_same_record_in_company_shared_view(self):
        import router_employee_workspace as ROUTER
        api=FastAPI()
        api.include_router(ROUTER.router)
        def read_only_conn():
            conn=sqlite3.connect(self.path.as_uri()+"?mode=ro",uri=True)
            conn.row_factory=sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return conn
        with (patch.object(ROUTER,"_actor",return_value=("usr_alex","admin")),
              patch.object(ROUTER,"_ro",side_effect=read_only_conn),
              TestClient(api) as client):
            response=client.get("/api/employee-workspace/customers/CUS-QEV/detail")
        self.assertEqual(response.status_code,200,response.text[:450])
        qev=response.json()["relations"]["contacts"][0]["qev_verification"]
        self.assertEqual(qev["status"],"blocked")
        self.assertFalse(qev["passed_for_ai"])


if __name__=="__main__":
    unittest.main()
