"""M6-22: complete original quick-add flow through signed B/C employees.

Entirely synthetic SQLite. This module must never touch Lanjing production.
"""
from __future__ import annotations
import os
import sqlite3
import unittest
from unittest.mock import patch

import customer_intake as INTAKE
import db
import app as REAL_APP
from test_multi_sales_real_workspace import RealCRMEmployeeWorkspaceTests


class EmployeeCustomerIntakeEndToEndTests(RealCRMEmployeeWorkspaceTests):
    def test_original_quick_add_is_opt_in_creator_bound_idempotent_and_held(self):
        path="/api/intake/quick"
        payload={
            "company_name":"Synthetic B Polymer Factory Ltd",
            "website":"https://www.synthetic-b-polymer.example",
            "country":"India",
            "notes":"Fake integration test, not a prospect",
            "owner_user_id":"usr_c",  # Must NEVER be trusted.
        }
        with patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)), \
             patch.object(REAL_APP,"DB_PATH",str(self.path)), \
             patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING"}):
            off=self.fetch("usr_b",path,method="POST",json=payload)
            self.assertEqual(off.status_code,423,off.text)
            with patch.dict(os.environ,{"CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED":"1"}):
                capability=self.fetch("usr_b","/api/employee-workspace/intake/capabilities")
                self.assertEqual(capability.status_code,200,capability.text)
                self.assertTrue(capability.json()["create_customer"])
                preview=self.fetch("usr_b","/api/employee-workspace/intake/preview?website=https%3A%2F%2Fwww.synthetic-b-polymer.example&name=Synthetic+B+Polymer+Factory+Ltd")
                self.assertEqual(preview.status_code,200,preview.text)
                self.assertIsNone(preview.json()["existing_customer_id"])
                first=self.fetch("usr_b",path,method="POST",json=payload)
                self.assertEqual(first.status_code,200,first.text)
                d=first.json()
                self.assertEqual(d["status"],"created_hold")
                self.assertIsNotNone(d["customer_id"])
                same=self.fetch("usr_b",path,method="POST",json=payload)
                self.assertEqual(same.status_code,200,same.text)
                self.assertEqual(same.json()["customer_id"],d["customer_id"])
                self.assertFalse(same.json()["created"])
                foreign=self.fetch("usr_c",path,method="POST",json=payload)
                self.assertEqual(foreign.status_code,200,foreign.text)
                self.assertEqual(foreign.json()["status"],"existing")
                self.assertEqual(foreign.json()["customer_id"],d["customer_id"])
                after=self.fetch("usr_c","/api/employee-workspace/customers/"+d["customer_id"]+"/detail")
                self.assertEqual(after.status_code,200)
                self.assertEqual(after.json()["customer"]["owner_user_id"],"usr_b")
                self.assertEqual(self.fetch("usr_c","/api/customers/"+d["customer_id"]+"/fields",
                                   method="PATCH",json={"name":"SHOULD_BE_FORBIDDEN"}).status_code,423)
        with sqlite3.connect(self.path) as conn:
            customer=conn.execute(
                "SELECT owner_user_id,excluded,status,exclude_reason,source_primary FROM customers WHERE id=?",
                (d["customer_id"],)).fetchone()
            self.assertEqual(customer[0],"usr_b")
            self.assertEqual(customer[1],1)
            self.assertEqual(customer[2],"待背调")
            self.assertIn("禁止自动发信",customer[3])
            self.assertEqual(customer[4],"Customer Intake")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM crm_customer_intake WHERE customer_id=?",
                (d["customer_id"],)).fetchone()[0],2)
            self.assertTrue(conn.execute(
                "SELECT COUNT(*) FROM customer_assignment_history WHERE customer_id=? AND new_user_id='usr_b'",
                (d["customer_id"],)).fetchone()[0]>=1)

    def test_url_only_creates_pending_submission_not_fake_company(self):
        with patch.dict(os.environ,{"CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED":"1",
                                 "CRM_ACTIVE_COMPANY":"LANJING"}),\
             patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)),\
             patch.object(REAL_APP,"DB_PATH",str(self.path)):
            result=self.fetch("usr_c","/api/intake/quick",method="POST",json={
                "website":"https://only-website-fake.example",
                "country":"Brazil"})
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()["status"],"pending")
            self.assertIsNone(result.json()["customer_id"])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers WHERE domain='only-website-fake.example'").fetchone()[0],0)

    def test_pending_website_only_requires_owner_confirmed_name_before_hold(self):
        with patch.dict(os.environ,{"CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED":"1",
                                 "CRM_ACTIVE_COMPANY":"LANJING"}),\
             patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)),\
             patch.object(REAL_APP,"DB_PATH",str(self.path)):
            created=self.fetch("usr_b","/api/intake/quick",method="POST",json={
                "website":"https://fake-website-only-for-approval.example",
                "notes":"Synthetic customer-intake approval"})
            self.assertEqual(created.status_code,200,created.text)
            self.assertEqual(created.json()["status"],"pending")
            sid=created.json()["submission_id"]
            self.assertTrue(sid.startswith("INT-"))
            path="/api/intake/submissions/"+sid+"/approve"
            other=self.fetch("usr_c",path,method="POST",json={
                "company_name":"Fake Approved LLC"})
            self.assertEqual(other.status_code,404,other.text)
            unnamed=self.fetch("usr_b",path,method="POST",json={})
            self.assertEqual(unnamed.status_code,409,unnamed.text)
            first=self.fetch("usr_b",path,method="POST",json={
                "company_name":"Synthetic Confirmed Buyer LLC"})
            self.assertEqual(first.status_code,200,first.text)
            self.assertEqual(first.json()["status"],"created_hold")
            again=self.fetch("usr_b",path,method="POST",json={
                "company_name":"Synthetic Confirmed Buyer LLC"})
            self.assertEqual(again.status_code,409,again.text)
            with sqlite3.connect(self.path) as conn:
                row=conn.execute(
                    "SELECT owner_user_id,excluded,status FROM customers WHERE id=?",
                    (first.json()["customer_id"],)).fetchone()
                self.assertEqual(row,("usr_b",1,"待背调"))
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM email_outbox").fetchone()[0],2)

    def test_reject_requires_reason_and_cannot_be_decided_by_other_employee(self):
        with patch.dict(os.environ,{"CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED":"1",
                                 "CRM_ACTIVE_COMPANY":"LANJING"}),\
             patch.object(INTAKE,"get_conn",lambda:db.get_conn(self.path)),\
             patch.object(REAL_APP,"DB_PATH",str(self.path)):
            create=self.fetch("usr_c","/api/intake/quick",method="POST",json={
                "website":"https://synthetic-reject-test.example"})
            self.assertEqual(create.status_code,200,create.text)
            sid=create.json()["submission_id"]
            url="/api/intake/submissions/"+sid+"/reject"
            self.assertEqual(self.fetch("usr_c",url,method="POST",json={}).status_code,422)
            self.assertEqual(self.fetch("usr_b",url,method="POST",json={
                "reason":"Unverified fake"}).status_code,404)
            okay=self.fetch("usr_c",url,method="POST",json={
                "reason":"Synthetic disqualified"})
            self.assertEqual(okay.status_code,200,okay.text)
            self.assertEqual(okay.json()["status"],"rejected")
            self.assertIsNone(okay.json()["customer_id"])
            with sqlite3.connect(self.path) as conn:
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM customers WHERE domain='synthetic-reject-test.example'").fetchone()[0],0)

    def test_auth_and_rollout_flag_are_enforced(self):
        off=self.fetch("usr_c","/api/employee-workspace/intake/capabilities")
        self.assertEqual(off.status_code,200,off.text)
        self.assertFalse(off.json()["create_customer"])
        bad=self.fetch("usr_c","/api/employee-workspace/intake/preview?website=localhost&name=Untrusted")
        self.assertEqual(bad.status_code,422)
        unsigned=self.client.post("/api/intake/quick",json={"company_name":"Unauthenticated"})
        self.assertIn(unsigned.status_code,(401,403,423))
        with patch.dict(os.environ,{"CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED":"1"}):
            self.assertEqual(self.fetch("usr_c","/api/employee-workspace/intake/capabilities").json()["create_customer"],True)


if __name__=="__main__":
    unittest.main()
