"""M1-M6 multi-sales safety regression tests: isolated SQLite + fake bridges.

No actual mailbox, WA, customer contact or production database is accessed.
"""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import httpx

import db
import email_mcp_client as OLD_EMAIL
import email_outbox_service as EMAIL_HASH
import multi_sales_identity as ID
import multi_sales_mailbox as MAIL
import multi_sales_whatsapp as WA
import sales_auth_context as AUTH
import whatsapp_scheduler_client as OLD_WA
import whatsapp_outbox_service as WA_HASH


class MultiSalesIdentityTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO crm_users(id,username,display_name,role,status) "
            "VALUES('usr_b','salesb','Sales B','sales','active')"
        )

    def tearDown(self):
        self.conn.close()

    def add_customer(self, cid="CUS-TEST"):
        self.conn.execute("INSERT INTO customers(id,name) VALUES(?,?)", (cid, "Fake Test Company"))

    def test_legacy_backfill_does_not_mutate_transport_state(self):
        self.add_customer()
        self.conn.execute(
            "INSERT INTO events(id,customer_id,channel,direction) "
            "VALUES('EVT-TEST','CUS-TEST','whatsapp','in')"
        )
        self.conn.execute(
            "INSERT INTO email_outbox(id,customer_id,status,approval_status) "
            "VALUES('EM-TEST','CUS-TEST','scheduled','approved')"
        )
        self.conn.execute(
            "INSERT INTO tasks(id,customer_id,action,status) "
            "VALUES('TSK-TEST','CUS-TEST','Follow up','open')"
        )
        result = ID.backfill_legacy_alex(self.conn)
        self.assertEqual(result["changed"], 1)
        self.assertTrue(ID.backfill_legacy_alex(self.conn)["already_applied"])
        cust = self.conn.execute("SELECT owner_user_id FROM customers").fetchone()
        self.assertEqual(cust[0], ID.ALEX_ID)
        event = self.conn.execute(
            "SELECT sales_owner_user_id,channel_account_id FROM activity_attribution"
        ).fetchone()
        self.assertEqual(event[:], (ID.ALEX_ID, ID.ALEX_WA_ACCOUNT_ID))
        old = self.conn.execute(
            "SELECT status,mailbox_account_id FROM email_outbox WHERE id='EM-TEST'"
        ).fetchone()
        self.assertEqual(old[:], ("scheduled", None))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM customer_assignment_history"
        ).fetchone()[0], 1)

    def test_first_creator_wins_and_explicit_handoff_only(self):
        self.add_customer()
        self.assertTrue(ID.assign_new_customer(
            self.conn,"CUS-TEST",user_id="usr_b",
            source="manual_create",performed_by_user_id="usr_b"
        ))
        self.assertFalse(ID.assign_new_customer(
            self.conn,"CUS-TEST",user_id="usr_b",source="manual_create"
        ))
        with self.assertRaises(ID.AssignmentError):
            ID.assign_new_customer(
                self.conn,"CUS-TEST",user_id=ID.ALEX_ID,source="prospect_promotion"
            )
        self.conn.execute(
            "INSERT INTO email_outbox(id,customer_id,status) "
            "VALUES('EM-PENDING','CUS-TEST','delivery_unconfirmed')"
        )
        with self.assertRaises(ID.AssignmentError):
            ID.transfer_customer(
                self.conn,"CUS-TEST",to_user_id=ID.ALEX_ID,
                performed_by_user_id=ID.ALEX_ID,reason="Test handoff"
            )
        self.conn.execute("UPDATE email_outbox SET status='cancelled' WHERE id='EM-PENDING'")
        result = ID.transfer_customer(
            self.conn,"CUS-TEST",to_user_id=ID.ALEX_ID,
            performed_by_user_id=ID.ALEX_ID,reason="Test handoff"
        )
        self.assertTrue(result["changed"])
        self.assertEqual(self.conn.execute(
            "SELECT owner_user_id FROM customers WHERE id='CUS-TEST'"
        ).fetchone()[0],ID.ALEX_ID)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM customer_assignment_history"
        ).fetchone()[0],2)

    def setup_mailbox(self):
        self.conn.execute(
            "INSERT INTO channel_accounts("
            "id,company_id,channel,address_normalized,verification_status,enabled)"
            "VALUES('mail_b','LANJING','email','b@lanjingchemical.com','verified',1)"
        )
        self.conn.execute(
            "INSERT INTO user_channel_bindings(user_id,account_id,is_default) "
            "VALUES('usr_b','mail_b',1)"
        )
        self.conn.execute(
            "INSERT INTO crm_user_preferences(user_id,default_email_account_id) "
            "VALUES('usr_b','mail_b')"
        )
        self.conn.execute(
            "INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status) "
            "VALUES('mail_b','http://127.0.0.1:4193','ready')"
        )
        self.conn.execute(
            "INSERT INTO email_account_signatures(account_id,signature_text,signature_html) "
            "VALUES('mail_b','Sales B signature','<b>Sales B signature</b>')"
        )

    def test_mailbox_signatures_owner_and_mock_routing(self):
        self.add_customer()
        ID.assign_new_customer(self.conn,"CUS-TEST",user_id="usr_b",source="manual_create")
        self.setup_mailbox()
        account=MAIL.bound_mailbox(self.conn,"usr_b","mail_b",for_send=True)
        signature=MAIL.signature_snapshot(self.conn,"mail_b")
        outbox={
            "customer_id":"CUS-TEST","sales_owner_user_id":"usr_b",
            "mailbox_account_id":"mail_b",
            "sender_identity_hash":MAIL.sender_snapshot_hash(account),
            "signature_snapshot_hash":signature["snapshot_hash"]
        }
        self.assertEqual(MAIL.validate_outbox_account(self.conn,outbox)["id"],"mail_b")
        with self.assertRaises(MAIL.MailboxIdentityError):
            MAIL.bound_mailbox(self.conn,"usr_b",ID.ALEX_EMAIL_ACCOUNT_ID,for_send=True)
        self.assertNotEqual(EMAIL_HASH.compute_content_hash(outbox),
                            EMAIL_HASH.compute_content_hash({**outbox,"mailbox_account_id":None}))
        def fake_bridge(request):
            if request.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING","mailbox_id":"b@lanjingchemical.com"
                })
            self.assertEqual(request.url.port,4193)
            self.assertEqual(json.loads(request.content)["expected_sender"],
                             "b@lanjingchemical.com")
            return httpx.Response(200,json={"ok":True,"status":"scheduled"})
        router=MAIL.EmailAccountTransport(transport=httpx.MockTransport(fake_bridge),
                                          allowed_ports={4193})
        result=router.request(self.conn,"usr_b","mail_b","POST","/email/schedule",
                              {"external_id":"test-job-id","to":"nobody@example.test"})
        self.assertEqual(result["status"],"scheduled")

    def test_whatsapp_sender_and_multi_account_history_key(self):
        self.add_customer()
        ID.assign_new_customer(self.conn,"CUS-TEST",user_id="usr_b",source="manual_create")
        self.conn.execute(
            "INSERT INTO channel_accounts("
            "id,company_id,channel,address_normalized,verification_status,enabled)"
            "VALUES('wa_b','LANJING','whatsapp','+8613900000000','verified',1)"
        )
        self.conn.execute(
            "INSERT INTO user_channel_bindings(user_id,account_id,is_default) "
            "VALUES('usr_b','wa_b',1)"
        )
        self.conn.execute(
            "INSERT INTO crm_user_preferences(user_id,default_wa_account_id) "
            "VALUES('usr_b','wa_b')"
        )
        self.conn.execute(
            "INSERT INTO whatsapp_transport_profiles("
            "wa_account_id,bridge_id,queue_namespace,status) "
            "VALUES('wa_b','http://127.0.0.1:41741','LANJING-B','ready')"
        )
        acct=WA.bound_whatsapp(self.conn,"usr_b","wa_b",operational=True)
        row={"customer_id":"CUS-TEST","sales_owner_user_id":"usr_b",
             "wa_account_id":"wa_b","sender_identity_hash":WA.sender_identity_hash(acct)}
        self.assertEqual(WA.validate_outbox_sender(self.conn,row)["id"],"wa_b")
        left=WA.scoped_history_hash("wa_b","+919000000000","msg1")
        right=WA.scoped_history_hash(ID.ALEX_WA_ACCOUNT_ID,"+919000000000","msg1")
        self.assertNotEqual(left,right)
        source={"recipient_name":"Fake","phone_e164":"+919000000000","message":"Test",
                "send_at_beijing":"2099-01-01 09:00","mode":"auto_send"}
        self.assertNotEqual(WA_HASH.content_hash(source),WA_HASH.content_hash({**source,**row}))
        def fake_bridge(req):
            if req.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING","queue_id":"LANJING-B",
                    "account_phone":"+8613900000000"
                })
            self.assertEqual(req.url.port,41741)
            return httpx.Response(200,json={"ok":True,"id":"fake-bridge-job"})
        router=WA.WhatsAppAccountTransport(
            transport=httpx.MockTransport(fake_bridge),allowed_ports={41741},
            token_resolver=lambda _: "fake-token",
        )
        self.assertTrue(router.request(
            self.conn,"usr_b","wa_b","POST","/v1/tasks",
            {"externalId":"fake-ext-id","message":"Test"}
        )["ok"])

    def test_new_draft_freezes_customer_owner_mailbox_and_hash(self):
        import multi_sales_email_policy as POLICY
        self.add_customer()
        ID.assign_new_customer(self.conn,"CUS-TEST",user_id="usr_b",source="manual_create")
        self.setup_mailbox()
        self.conn.execute(
            "INSERT INTO email_outbox(id,customer_id,status,approval_status,to_addr,subject,"
            "body_text,body_html) VALUES('EML-TEST','CUS-TEST','awaiting_approval',"
            "'awaiting_approval','buyer@example.test','Test','Hello','<p>Hello</p>')"
        )
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            binding=POLICY.freeze_new_draft(self.conn,"EML-TEST")
            self.assertEqual(binding["owner_user_id"],"usr_b")
            self.assertEqual(binding["mailbox_account_id"],"mail_b")
            draft=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-TEST'"
            ).fetchone())
            self.assertEqual(draft["content_hash"],EMAIL_HASH.compute_content_hash(draft))
            self.assertIsNone(draft["approved_content_hash"])
            self.assertTrue(POLICY.approval_identity_errors(self.conn,draft))
            draft["body_text"] += "\nSales B signature"
            draft["body_html"] += "<b>Sales B signature</b>"
            self.assertFalse(POLICY.approval_identity_errors(self.conn,draft))
            draft["mailbox_account_id"]=ID.ALEX_EMAIL_ACCOUNT_ID
            self.assertTrue(POLICY.approval_identity_errors(self.conn,draft))
            with self.assertRaises(MAIL.MailboxIdentityError):
                POLICY.freeze_new_draft(self.conn,"EML-TEST")

    def test_new_draft_without_personal_mailbox_stays_review_only(self):
        import multi_sales_email_policy as POLICY
        self.add_customer()
        ID.assign_new_customer(self.conn,"CUS-TEST",user_id="usr_b",source="manual_create")
        self.conn.execute(
            "INSERT INTO email_outbox(id,customer_id,status,approval_status) "
            "VALUES('EML-NO-MAIL','CUS-TEST','awaiting_approval','awaiting_approval')"
        )
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            frozen=POLICY.freeze_new_draft(self.conn,"EML-NO-MAIL")
            self.assertFalse(frozen["ready"])
            row=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-NO-MAIL'"
            ).fetchone())
            self.assertEqual(row["sales_owner_user_id"],"usr_b")
            self.assertIsNone(row["mailbox_account_id"])
            self.assertTrue(POLICY.approval_identity_errors(self.conn,row))

    def test_single_alex_mode_does_not_rehash_existing_draft(self):
        import multi_sales_email_policy as POLICY
        self.add_customer()
        self.conn.execute(
            "INSERT INTO email_outbox(id,customer_id,status,approval_status,content_hash) "
            "VALUES('EML-LEGACY','CUS-TEST','awaiting_approval','awaiting_approval','hash-as-is')"
        )
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0"}):
            self.assertFalse(POLICY.freeze_new_draft(self.conn,"EML-LEGACY")["changed"])
            row=dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-LEGACY'"
            ).fetchone())
            self.assertEqual(row["content_hash"],"hash-as-is")
            self.assertIsNone(row["mailbox_account_id"])

    def test_human_approver_must_have_trusted_mailbox_binding(self):
        import multi_sales_email_policy as POLICY
        self.add_customer()
        ID.assign_new_customer(self.conn,"CUS-TEST",user_id="usr_b",source="manual_create")
        self.setup_mailbox()
        row={"mailbox_account_id":"mail_b","sales_owner_user_id":"usr_b"}
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            self.assertEqual(
                POLICY.authorized_approver(self.conn,"usr_b",row)["display_name"],
                "Sales B",
            )
            with self.assertRaises(MAIL.MailboxIdentityError):
                POLICY.authorized_approver(self.conn,ID.ALEX_ID,row)
            # Explicit delegate permission, not admin status, enables approval.
            self.conn.execute(
                "INSERT INTO user_channel_bindings(user_id,account_id,permission) "
                "VALUES(?,?,'delegate')",(ID.ALEX_ID,"mail_b"),
            )
            self.assertEqual(
                POLICY.authorized_approver(self.conn,ID.ALEX_ID,row)["user_id"],
                ID.ALEX_ID,
            )
            self.conn.execute("UPDATE user_channel_bindings SET active=0 "
                              "WHERE user_id=? AND account_id=?",(ID.ALEX_ID,"mail_b"))
            with self.assertRaises(MAIL.MailboxIdentityError):
                POLICY.authorized_approver(self.conn,ID.ALEX_ID,row)

    def test_new_event_owner_is_snapshot_not_dynamic_after_transfer(self):
        self.add_customer()
        ID.assign_new_customer(
            self.conn,"CUS-TEST",user_id="usr_b",source="manual_create",
            performed_by_user_id="usr_b",
        )
        self.conn.execute(
            "INSERT INTO events(id,customer_id,channel,direction) "
            "VALUES('EVT-B','CUS-TEST','email','in')"
        )
        first = self.conn.execute(
            "SELECT sales_owner_user_id,channel_account_id,attribution_method "
            "FROM activity_attribution WHERE event_id='EVT-B'"
        ).fetchone()
        self.assertEqual(first[:],("usr_b",None,"owner_at_event_creation"))
        ID.transfer_customer(
            self.conn,"CUS-TEST",to_user_id=ID.ALEX_ID,
            performed_by_user_id=ID.ALEX_ID,reason="Mock transfer",
        )
        original = self.conn.execute(
            "SELECT sales_owner_user_id FROM activity_attribution WHERE event_id='EVT-B'"
        ).fetchone()[0]
        self.assertEqual(original,"usr_b")
        self.conn.execute(
            "INSERT INTO events(id,customer_id,channel,direction) "
            "VALUES('EVT-A','CUS-TEST','email','out')"
        )
        new = self.conn.execute(
            "SELECT sales_owner_user_id FROM activity_attribution WHERE event_id='EVT-A'"
        ).fetchone()[0]
        self.assertEqual(new,ID.ALEX_ID)

    def test_signed_request_and_legacy_send_blocked_when_multiuser(self):
        signature=AUTH.make_headers(
            "POST","/api/test",b"body","usr_b","test-secret",timestamp=1000
        )
        self.assertEqual(AUTH.verify_headers(
            "POST","/api/test",b"body",signature,"test-secret",now=1001
        ),"usr_b")
        with self.assertRaises(AUTH.IdentityAssertionError):
            AUTH.verify_headers(
                "POST","/api/test",b"tampered",signature,"test-secret",now=1001
            )
        with patch.dict(os.environ,{
            "CRM_MULTI_USER_AUTH":"1","CRM_ACTIVE_COMPANY":"LANJING"
        }):
            with self.assertRaises(OLD_EMAIL.EmailMCPError):
                OLD_EMAIL._request("POST","/email/schedule",{"external_id":"no-sending"})
            with self.assertRaises(OLD_WA.WhatsAppSchedulerError):
                OLD_WA._request("POST","/v1/tasks",{"externalId":"no-sending"})




class MultiSalesResultReconciliationTests(unittest.TestCase):
    """Temporary DB only; fake bridge health and job lookup, no SMTP operations."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.temp = tempfile.TemporaryDirectory(prefix="test_multi_sales_result_")
        self.path = str(Path(self.temp.name) / "crm.db")
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        db.init_db(c)
        c.execute("INSERT INTO crm_users(id,username,display_name,role,status) "
                  "VALUES('usr_b','salesb','Sales B','sales','active')")
        c.execute("INSERT INTO customers(id,name,owner,owner_user_id) "
                  "VALUES('CUS-B','Test B','Sales B','usr_b')")
        c.execute("INSERT INTO channel_accounts(id,company_id,channel,address_normalized,"
                  "verification_status,enabled) VALUES('mail_b','LANJING','email',"
                  "'b@lanjingchemical.com','verified',1)")
        c.execute("INSERT INTO user_channel_bindings(user_id,account_id) VALUES('usr_b','mail_b')")
        c.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status) "
                  "VALUES('mail_b','http://127.0.0.1:4193','ready')")
        c.execute("INSERT INTO email_outbox(id,customer_id,status,approval_status,"
                  "sales_owner_user_id,mailbox_account_id) VALUES('EML-B','CUS-B','scheduled',"
                  "'approved','usr_b','mail_b')")
        c.commit()
        c.close()

    def tearDown(self):
        self.temp.cleanup()

    def conn(self):
        c = sqlite3.connect(self.path)
        c.row_factory = sqlite3.Row
        return c

    def test_mail_outbound_and_cancel_use_personal_mcp(self):
        import multi_sales_email_dispatch as DISPATCH
        c=self.conn()
        c.execute("""UPDATE email_outbox SET content_hash='test-approval-hash',
            approved_content_hash='test-approval-hash',
            approved_by_user_id='usr_b',approved_at='2026-10-31 09:30:00',
            status='approved' WHERE id='EML-B'""")
        c.commit()
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-B'").fetchone())
        requests=[]
        def mock_bridge(request):
            requests.append((request.url.port,request.url.path))
            if request.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                     "mailbox_id":"b@lanjingchemical.com"})
            if request.url.path=="/email/jobs/EML-B":
                return httpx.Response(404,json={"ok":False,"status":"not_found"})
            if request.url.path=="/email/schedule":
                body=json.loads(request.content)
                self.assertEqual(body["expected_sender"],"b@lanjingchemical.com")
                self.assertEqual(body["request_hash"],"test-approval-hash")
                return httpx.Response(200,json={"ok":True,"status":"scheduled"})
            if request.url.path=="/email/cancel":
                body=json.loads(request.content)
                self.assertEqual(body["msgid"],"fake-B-job-id")
                return httpx.Response(200,json={"ok":True,"status":"cancelled"})
            raise AssertionError("Wrong path " + request.url.path)
        original=MAIL.EmailAccountTransport
        def factory(*args,**kwargs):
            return original(transport=httpx.MockTransport(mock_bridge),
                            allowed_ports={4193})
        with patch.dict(os.environ,{"CRM_PERSONAL_DISPATCH_ENABLED":"1"}), \
             patch.object(DISPATCH.MAIL,"EmailAccountTransport",side_effect=factory), \
             patch.object(DISPATCH.POLICY,"approval_identity_errors",return_value=[]), \
             patch.object(DISPATCH.EMC,"schedule",side_effect=AssertionError("Alex called")), \
             patch.object(DISPATCH.EMC,"cancel",side_effect=AssertionError("Alex called")):
            self.assertEqual(DISPATCH.job(c,row,"EML-B")["status"],"not_found")
            with self.assertRaises(DISPATCH.EMC.EmailMCPError):
                DISPATCH.dispatch(c,row,{"external_id":"EML-B",
                    "request_hash":"test-approval-hash"},mode="schedule")
            answer=DISPATCH.dispatch(c,row,{"external_id":"EML-B",
                "request_hash":"test-approval-hash","expected_sender":"alex@lanjingchemical.com"},
                mode="schedule",employee_actor="usr_b")
            self.assertEqual(answer["status"],"scheduled")
            cancelled=DISPATCH.cancel(c,row,"fake-B-job-id")
            self.assertEqual(cancelled["status"],"cancelled")
        self.assertTrue(requests and all(port==4193 for port,_ in requests))
        c.close()

    def test_original_sender_mismatch_or_missing_id_never_fallback(self):
        import multi_sales_email_dispatch as DISPATCH
        c=self.conn()
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-B'").fetchone())
        row["transport_job_account_id"]="mail_alex_lanjing"
        with patch.object(DISPATCH.EMC,"job",side_effect=AssertionError("wrong queue")):
            with self.assertRaises(DISPATCH.EMC.EmailMCPError):
                DISPATCH.job(c,row,"EML-B")
        row["mailbox_account_id"]=None
        with patch.object(DISPATCH.EMC,"send_now",side_effect=AssertionError("wrong sender")):
            with self.assertRaises(DISPATCH.EMC.EmailMCPError):
                DISPATCH.dispatch(c,row,{"external_id":"EML-B"},mode="send")
        c.close()

    def test_reads_personal_mailbox_only_and_preserves_unknown_result(self):
        import email_result_sync as SYNC
        hits = []
        def mock_bridge(request):
            hits.append((request.url.port, request.url.path))
            if request.url.path == "/health":
                return httpx.Response(200, json={
                    "ok":True,"company_id":"LANJING","mailbox_id":"b@lanjingchemical.com",
                    "read_only":True,
                })
            return httpx.Response(404,json={"ok":False,"status":"not_found"})
        transport = httpx.MockTransport(mock_bridge)
        original = MAIL.EmailAccountTransport
        def factory(*args, **kwargs):
            return original(transport=transport, allowed_ports={4193})
        with patch.object(SYNC, "get_conn", side_effect=self.conn), \
             patch.object(SYNC.MULTI_MAIL, "EmailAccountTransport", side_effect=factory), \
             patch.object(SYNC.EMC, "job", side_effect=AssertionError("Do not touch Alex's queue")):
            result = SYNC.sync_one("EML-B")
        self.assertTrue(result["ok"])
        self.assertFalse(result["found"])
        self.assertEqual(hits, [(4193,"/health"),(4193,"/email/jobs/EML-B")])
        c = self.conn()
        try:
            self.assertEqual(c.execute(
                "SELECT status FROM email_outbox WHERE id='EML-B'"
            ).fetchone()[0],"scheduled")
        finally:c.close()

    def test_suspended_user_readonly_reconcile_but_sending_stays_blocked(self):
        c=self.conn()
        c.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_b'")
        c.execute("UPDATE user_channel_bindings SET active=0 WHERE user_id='usr_b'")
        c.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_b'")
        c.commit()
        def fake_bridge(request):
            if request.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                    "mailbox_id":"b@lanjingchemical.com","read_only":True})
            return httpx.Response(200,json={"ok":True,"status":"scheduled"})
        t=MAIL.EmailAccountTransport(
            transport=httpx.MockTransport(fake_bridge),allowed_ports={4193})
        try:
            result=t.request(c,"usr_b","mail_b","GET","/email/jobs/EML-B",
                             allow_statuses={"not_found"})
            self.assertEqual(result["status"],"scheduled")
            with self.assertRaises(MAIL.MailboxIdentityError):
                t.request(c,"usr_b","mail_b","POST","/email/send",
                          {"external_id":"fake-only"})
        finally:c.close()

    def test_bridge_identity_mismatch_does_not_fallback_or_change_db(self):
        import email_result_sync as SYNC
        before=None
        c=self.conn()
        before=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-B'").fetchone())
        c.close()
        def wrong_identity(request):
            return httpx.Response(200,json={
                "ok":True,"company_id":"LANJING","mailbox_id":"alex@lanjingchemical.com",
            })
        original=MAIL.EmailAccountTransport
        def factory(*args,**kwargs):
            return original(transport=httpx.MockTransport(wrong_identity),
                            allowed_ports={4193})
        with patch.object(SYNC,"get_conn",side_effect=self.conn), \
             patch.object(SYNC.MULTI_MAIL,"EmailAccountTransport",side_effect=factory), \
             patch.object(SYNC.EMC,"job",side_effect=AssertionError("Wrong fallback")):
            r=SYNC.sync_one("EML-B")
        self.assertFalse(r["ok"])
        c=self.conn()
        try:
            after=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-B'").fetchone())
            self.assertEqual(before,after)
        finally:c.close()

    def test_missing_employee_sender_id_never_falls_back_to_alex(self):
        import email_result_sync as SYNC
        c=self.conn()
        c.execute("UPDATE email_outbox SET mailbox_account_id=NULL WHERE id='EML-B'")
        c.commit()
        c.close()
        with patch.object(SYNC,"get_conn",side_effect=self.conn), \
             patch.object(SYNC.EMC,"job",side_effect=AssertionError("Wrong fallback")):
            r=SYNC.sync_one("EML-B")
        self.assertFalse(r["ok"])
        self.assertIn("no frozen mailbox",r["error"])
if __name__ == "__main__":
    unittest.main()
