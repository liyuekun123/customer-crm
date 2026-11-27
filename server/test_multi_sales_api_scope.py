"""M6-09 opt-in request ownership policy, test data only."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI,HTTPException
from starlette.requests import Request

import db
import multi_sales_api_scope as PERM
import router_write as RW


class SalesScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m6_09_fake_")
        self.dbpath=Path(self.tmp.name)/"fake.db"
        self.c=sqlite3.connect(self.dbpath)
        self.c.row_factory=sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.c)
        for suffix in ("b","c"):
            self.c.execute(
                """INSERT INTO crm_users(id,username,display_name,role,status)
                   VALUES(?,?,?,'sales','active')""",
                ("usr_"+suffix,"sales"+suffix,"Fake "+suffix),
            )
            self.c.execute(
                """INSERT INTO customers(id,name,owner_user_id,domain)
                   VALUES(?,?,?,?)""",
                ("C-"+suffix,"Fake "+suffix+" Polymer","usr_"+suffix,
                 suffix+".example.test"),
            )
            self.c.execute(
                """INSERT INTO channel_accounts(
                   id,company_id,channel,address_normalized,verification_status,enabled)
                   VALUES(?,'LANJING','email',?,'verified',0)""",
                ("mail_"+suffix,suffix+"@lanjing.test"),
            )
            self.c.execute(
                """INSERT INTO contacts(id,customer_id,email)
                   VALUES(?,?,?)""",("CON-"+suffix,"C-"+suffix,suffix+"@example.test"),
            )
            self.c.execute(
                """INSERT INTO quotes(id,customer_id,product_name)
                   VALUES(?,?,?)""",("Q-"+suffix,"C-"+suffix,"AO168"),
            )
            self.c.execute(
                """INSERT INTO events(id,customer_id,channel,direction)
                   VALUES(?,?,'email','in')""",("EV-"+suffix,"C-"+suffix),
            )
            self.c.execute(
                """INSERT INTO tasks(id,customer_id,status)
                   VALUES(?,?,'open')""",("TSK-"+suffix,"C-"+suffix),
            )
            self.c.execute(
                """INSERT INTO email_outbox(
                   id,customer_id,status,approval_status,
                   sales_owner_user_id,mailbox_account_id)
                   VALUES(?,?,'awaiting_approval','awaiting_approval',?,?)""",
                ("EMAIL-"+suffix,"C-"+suffix,"usr_"+suffix,"mail_"+suffix),
            )
            self.c.execute(
                """INSERT INTO sales_opportunities(id,customer_id,title)
                   VALUES(?,?,?)""",("OPP-"+suffix,"C-"+suffix,"Fake trial"),
            )
            self.c.execute(
                """INSERT INTO opportunity_samples(id,opportunity_id,customer_id,created_at,updated_at)
                   VALUES(?,?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",("SAMPLE-"+suffix,"OPP-"+suffix,"C-"+suffix),
            )
        self.c.commit()

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def check(self,kind,template,value,*,actor="usr_b",role="sales",method="PATCH"):
        return PERM.authorize(self.c,actor_id=actor,role=role,
            template=template,params={kind:value},method=method)

    def test_customer_owner_required_for_create_profile_and_nested_writes(self):
        for endpoint,method in (
            ("/api/customers/{cid}/fields","PATCH"),
            ("/api/customers/{cid}/profile","PUT"),
            ("/api/customers/{cid}/email-outbox","POST"),
            ("/api/customers/{cid}/quotes","POST"),
        ):
            self.assertEqual(self.check("cid",endpoint,"C-b",method=method),"customer_owner")
            with self.assertRaises(PERM.ScopeViolation):
                self.check("cid",endpoint,"C-c",method=method)
        with self.assertRaises(PERM.ScopeViolation):
            self.check("cid","/api/customers/{cid}/fields","MISSING")

    def test_contact_quote_event_and_task_ids_resolve_real_owner(self):
        for template,param,first in (
            ("/api/contacts/{cid}","cid","CON-"),
            ("/api/quotes/{qid}","qid","Q-"),
            ("/api/events/{eid}","eid","EV-"),
            ("/api/tasks/{task_id}/generate-followup","task_id","TSK-"),
            ("/api/opportunities/{opportunity_id}","opportunity_id","OPP-"),
            ("/api/samples/{sample_id}/shipment","sample_id","SAMPLE-"),
        ):
            self.assertEqual(self.check(param,template,first+"b"),"resource_owner")
            with self.assertRaises(PERM.ScopeViolation):
                self.check(param,template,first+"c")

    def test_email_approval_and_send_need_sender_and_customer_bound(self):
        self.assertEqual(self.check("email_id","/api/email-outbox/{email_id}/approve",
                                    "EMAIL-b",method="POST"),"resource_owner")
        with self.assertRaises(PERM.ScopeViolation):
            self.check("email_id","/api/email-outbox/{email_id}/approve","EMAIL-c",method="POST")
        self.c.execute("UPDATE email_outbox SET mailbox_account_id=NULL WHERE id='EMAIL-b'")
        with self.assertRaises(PERM.ScopeViolation):
            self.check("email_id","/api/email-outbox/{email_id}/send-now","EMAIL-b",method="POST")

    def test_engagement_api_is_personally_owned_and_never_bulk_writable(self):
        for action in ("prepare","revoke"):
            template="/api/employee-workspace/engagement/v1/emails/{email_id}/"+action
            self.assertEqual(self.check("email_id",template,"EMAIL-b",method="POST"),
                             "engagement_email_owner")
            with self.assertRaises(PERM.ScopeViolation):
                self.check("email_id",template,"EMAIL-c",method="POST")
        template="/api/employee-workspace/engagement/v1/contacts/{contact_id}/permission"
        self.assertEqual(self.check("contact_id",template,"CON-b",method="POST"),
                         "engagement_contact_owner")
        with self.assertRaises(PERM.ScopeViolation):
            self.check("contact_id",template,"CON-c",method="POST")
        with self.assertRaises(PERM.ScopeViolation):
            PERM.authorize(self.c,actor_id="usr_b",role="sales",
                template="/api/employee-workspace/engagement/v1/observations",
                params={},method="POST")

    def test_admin_not_automatically_able_to_edit_other_customer(self):
        with self.assertRaises(PERM.ScopeViolation):
            self.check("cid","/api/customers/{cid}/fields","C-b",actor="usr_alex",role="admin")
        with self.assertRaises(PERM.ScopeViolation):
            self.check("cid","/api/customers/{cid}/handoff","C-b",actor="usr_b",method="POST")
        self.assertEqual(self.check("cid","/api/customers/{cid}/handoff",
                                    "C-b",actor="usr_alex",role="admin",method="POST"),"admin_operation")

    def test_global_bulk_and_worker_writes_fail_closed_even_admin(self):
        for template in (
            "/api/customers/bulk-fields","/api/contacts/bulk-verify",
            "/api/email-outbox/sync-results","/api/task-work/process",
            "/api/orchestrator/run-once","/api/email-ai/analyze-pending",
            "/api/whatsapp-outbox/{outbox_id}/approve",
        ):
            for actor,role in (("usr_b","sales"),("usr_alex","admin")):
                with self.assertRaises(PERM.ScopeViolation):
                    PERM.authorize(self.c,actor_id=actor,role=role,
                                   template=template,params={},method="POST")

    def test_personal_account_and_promote_use_downstream_specific_authorizers(self):
        self.assertEqual(self.check("account_id","/api/email-accounts/{account_id}/signature",
                                    "mail_b",method="PUT"),"personally_bound_operation")
        self.assertEqual(self.check("candidate_id","/api/prospects/{candidate_id}/promote",
                                    "P-B",method="POST"),"human_prospect_promotion")
        with self.assertRaises(PERM.ScopeViolation):
            self.check("candidate_id","/api/prospects/{candidate_id}/promote-category",
                       "P-B",method="POST")
        with self.assertRaises(PERM.ScopeViolation):
            PERM.authorize(self.c,actor_id="usr_b",role="admin",
                           template="/api/customers",params={},method="POST")

    def test_known_server_route_template_not_client_forged(self):
        app=FastAPI()
        @app.patch("/api/customers/{cid}/fields")
        def patch_fields(cid:str):
            return {"id":cid}
        scope={"type":"http","method":"PATCH","scheme":"https",
               "path":"/api/customers/C-c/fields","root_path":"",
               "query_string":b"","headers":[],"app":app}
        request=Request(scope)
        with self.assertRaises(PERM.ScopeViolation):
            PERM.authorize_http(self.c,request,actor_id="usr_b",role="sales")
        scope["path"]="/api/customers/C-b/fields"
        self.assertEqual(PERM.authorize_http(self.c,Request(scope),
                        actor_id="usr_b",role="sales"),"customer_owner")

    def test_real_http_middleware_blocks_cross_employee_before_handler_runs(self):
        import asyncio
        from fastapi.responses import JSONResponse
        from unittest.mock import patch
        with patch.dict(os.environ,{
            "CRM_TEST_MODE":"1","CRM_MULTI_USER_AUTH":"1",
            "CRM_DB":str(self.dbpath),
        }):
            import app as CRM_APP
            touched=[]
            async def next_handler(request):
                touched.append(request.url.path)
                return JSONResponse({"would_write":True})
            async def one(path,method="PATCH"):
                async def receive():
                    return {"type":"http.request","body":b"","more_body":False}
                scope={
                    "type":"http","method":method,"path":path,"root_path":"",
                    "scheme":"http","headers":[],"query_string":b"",
                    "app":CRM_APP.app,"server":("localhost",4180),
                    "client":("test",1234),
                }
                return await CRM_APP.crm_verified_employee_context(
                    Request(scope,receive=receive),next_handler)
            with (patch.object(CRM_APP.SALES_AUTH,"enabled",return_value=True),
                  patch.object(CRM_APP.SALES_AUTH,"get_verified_user",
                      return_value={"id":"usr_b","role":"sales","status":"active"}),
                  patch.object(CRM_APP.COMPANY_SCOPE,"selected_db",
                      return_value=self.dbpath)):
                denied=asyncio.run(one("/api/customers/C-c/fields"))
                self.assertEqual(denied.status_code,403)
                denied_email=asyncio.run(one("/api/email-outbox/EMAIL-c/approve","POST"))
                self.assertEqual(denied_email.status_code,403)
                denied_worker=asyncio.run(one("/api/task-work/process","POST"))
                self.assertEqual(denied_worker.status_code,403)
                self.assertEqual(touched,[])
                permitted=asyncio.run(one("/api/customers/C-b/fields"))
                self.assertEqual(permitted.status_code,200)
                self.assertEqual(touched,["/api/customers/C-b/fields"])

    def test_duplicate_customer_update_requires_creator_ownership(self):
        request=SimpleNamespace(state=SimpleNamespace(crm_user_id="usr_b"))
        payload=RW.CustomerIn(name="Fake c Polymer",domain="c.example.test",
                              on_conflict="update",notes="Must be blocked")
        original=RW.get_conn
        def connect():
            c=sqlite3.connect(self.dbpath)
            c.row_factory=sqlite3.Row
            return c
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}),patch.object(
                RW,"get_conn",side_effect=connect):
            with self.assertRaises(HTTPException) as rejection:
                RW.create_customer(payload,request=request)
            self.assertEqual(rejection.exception.status_code,403)
        self.assertEqual(self.c.execute(
            "SELECT notes FROM customers WHERE id='C-c'").fetchone()[0],None)
        # Exact same owner can still use its normal duplicate update workflow.
        own=RW.CustomerIn(name="Fake b Polymer",domain="b.example.test",
                          on_conflict="update",notes="Only owner B")
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}),patch.object(
                RW,"get_conn",side_effect=connect):
            result=RW.create_customer(own,request=request)
            self.assertFalse(result["created"])
        self.assertEqual(self.c.execute(
            "SELECT notes FROM customers WHERE id='C-b'").fetchone()[0],"Only owner B")


if __name__=="__main__":
    unittest.main()
