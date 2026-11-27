"""M6-27 Iris isolated Email MCP, fake SQLite and no real email transports."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock,patch

import httpx
from starlette.requests import Request

import db
import iris_email_bridge as IRIS
import multi_sales_formal_channels as CHANNELS
import multi_sales_mailbox as MAIL
import email_outbox_service as EOS


class IrisEmailIsolationTests(unittest.TestCase):
    def setUp(self):
        self.dir=tempfile.TemporaryDirectory(prefix="m627_mail_fake_")
        self.addCleanup(self.dir.cleanup)
        self.path=Path(self.dir.name)/"fixture.db"
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.uid="usr_test_iris"
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
          VALUES(?,'iris@lanjingchemical.com','Iris Fake','sales','active')""",(self.uid,))
        self.conn.execute("""INSERT INTO channel_accounts(id,company_id,channel,
          address_normalized,verification_status,enabled)
          VALUES('mail_iris_fake','LANJING','email','iris@lanjingchemical.com','unverified',0)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
           user_id,account_id,permission,is_default,active)
           VALUES(?,'mail_iris_fake','owner',1,1)""",(self.uid,))
        self.conn.execute("INSERT INTO crm_user_preferences(user_id,default_email_account_id) VALUES(?,'mail_iris_fake')",(self.uid,))
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(
          mailbox_account_id,status,transport_key)
          VALUES('mail_iris_fake','unconfigured',NULL)""")
        self.conn.commit()
        self.patch_db=patch.object(IRIS,"CRM_DB",self.path)
        self.patch_db.start()
        self.addCleanup(self.patch_db.stop)
        self.addCleanup(self.conn.close)

    def authorize(self):
        self.conn.execute("""UPDATE channel_accounts SET enabled=1,
            verification_status='verified' WHERE id='mail_iris_fake'""")
        self.conn.execute("""UPDATE mailbox_transport_profiles SET status='ready',
            transport_key='http://127.0.0.1:4193' WHERE mailbox_account_id='mail_iris_fake'""")
        self.conn.commit()

    def seed_approved(self):
        self.authorize()
        self.conn.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-FICT','Fictional Buyer',?)",(self.uid,))
        self.conn.execute("""INSERT INTO email_account_signatures(account_id,
            signature_text,signature_html,show_logo,version,updated_by_user_id,updated_at)
            VALUES('mail_iris_fake','Best regards, Iris','<div>Best regards, Iris</div>',
                   0,1,?,'2026-10-30 09:00:00')""",(self.uid,))
        mailbox=dict(self.conn.execute("SELECT * FROM channel_accounts WHERE id='mail_iris_fake'").fetchone())
        signature=MAIL.signature_snapshot(self.conn,'mail_iris_fake')
        data={"id":"EML-FICT","customer_id":"CUS-FICT",
              "mailbox_account_id":"mail_iris_fake","sales_owner_user_id":self.uid,
              "to_addr":"buyer@example.test","subject":"Fictional quote",
              "body_text":"Hello\nBest regards, Iris","body_html":"<div>Hello</div>",
              "attachments_json":"[]","references_json":"[]",
              "status":"approved","approval_status":"approved",
              "approved_by_user_id":self.uid,"approved_at":"2026-10-30 12:00:00",
              "sender_identity_hash":MAIL.sender_snapshot_hash(mailbox),
              "signature_snapshot_hash":signature['snapshot_hash']}
        data['content_hash']=EOS.compute_content_hash(data)
        data['approved_content_hash']=data['content_hash']
        names=list(data)
        self.conn.execute("INSERT INTO email_outbox("+",".join(names)+") VALUES("+
                          ",".join('?' for _ in names)+")",tuple(data.values()))
        self.conn.commit()
        message=EmailMessage()
        message['From']='Iris <iris@lanjingchemical.com>'
        message['To']=data['to_addr']
        message['Subject']=data['subject']
        message['Message-ID']='<fict-iris-mcp@example.test>'
        message.set_content(data['body_text'])
        message.add_alternative(data['body_html'],subtype="html")
        queue_path=Path(self.dir.name)/'iris-only-queue.sqlite'
        with sqlite3.connect(queue_path) as queue:
            queue.execute("""CREATE TABLE outbox(
                smtp_message_id TEXT, external_id TEXT, mode TEXT,
                request_hash TEXT,status TEXT,to_addr TEXT,cc TEXT,
                subject TEXT,body TEXT,html TEXT,attachments TEXT,
                in_reply_to TEXT,references_json TEXT,send_at_cst TEXT)""")
            queue.execute("INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ('<fict-iris-mcp@example.test>','EML-FICT','immediate',
                 data['content_hash'],'sending',data['to_addr'],'',data['subject'],
                 data['body_text'],data['body_html'],'[]','','[]',''))
        queue_patch=patch.object(IRIS,'QUEUE',queue_path)
        queue_patch.start();self.addCleanup(queue_patch.stop)
        return data,message

    def fake_request(self,path="/health",payload=None):
        method="GET" if payload is None else "POST"
        content=json.dumps(payload).encode() if payload is not None else b""
        async def receive():return {"type":"http.request","body":content,"more_body":False}
        return Request({"type":"http","path":path,"method":method,
                        "headers":[],"query_string":b""},receive=receive)

    def test_bridge_never_uses_alex_and_needs_exact_current_owner_grant(self):
        self.assertFalse(IRIS._crm_state())
        self.authorize()
        self.assertTrue(IRIS._crm_state())
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",(self.uid,))
        self.conn.commit()
        self.assertFalse(IRIS._crm_state())
        self.conn.execute("UPDATE crm_users SET status='active' WHERE id=?",(self.uid,))
        self.conn.execute("""UPDATE mailbox_transport_profiles SET
            transport_key='http://127.0.0.1:4192' WHERE mailbox_account_id='mail_iris_fake'""")
        self.conn.commit()
        self.assertFalse(IRIS._crm_state())

    def test_scheduled_smtp_rechecks_employee_authorization_at_actual_send(self):
        fake_send=MagicMock(return_value="fake-smtp-receipt")
        guarded=IRIS._guarded_smtp(fake_send)
        with self.assertRaises(RuntimeError):guarded(object())
        fake_send.assert_not_called()
        data,message=self.seed_approved()
        with self.assertRaises(RuntimeError):guarded(message)
        fake_send.assert_not_called()
        with patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            IRIS.SMTP_RELEASE_ENV:"1",
            IRIS.IMMEDIATE_RELEASE_ENV:"1"}):
            self.assertEqual(guarded(message),"fake-smtp-receipt")
        fake_send.assert_called_once()
        self.conn.execute("UPDATE email_outbox SET approved_content_hash=NULL WHERE id='EML-FICT'")
        self.conn.commit()
        with self.assertRaises(RuntimeError):guarded(message)
        fake_send.assert_called_once()
        self.conn.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_iris_fake'")
        self.conn.commit()
        with self.assertRaises(RuntimeError):guarded(message)
        fake_send.assert_called_once()

    def test_health_and_outbound_require_independent_identity(self):
        stub=SimpleNamespace(email_send=MagicMock(),email_schedule=MagicMock(),
                             SVC=SimpleNamespace(sched=SimpleNamespace(running=False)))
        with patch.object(IRIS,"SOURCE",stub):
            response=asyncio.run(IRIS.health(self.fake_request()))
            result=json.loads(response.body)
            self.assertEqual(result["mailbox_id"],"iris@lanjingchemical.com")
            self.assertTrue(result["read_only"])
            denied=asyncio.run(IRIS.outbound(self.fake_request("/email/send",{
                "approved":True,"expected_sender":"iris@lanjingchemical.com",
                "external_id":"EML-TEST","request_hash":"a"*64})))
            self.assertEqual(denied.status_code,423)
            stub.email_send.assert_not_called()

    def test_wrong_sender_never_hits_mail_dispatch_when_authorized(self):
        approved,_=self.seed_approved()
        async def fake_send(req):return IRIS.JSONResponse({"ok":True})
        stub=SimpleNamespace(email_send=fake_send,email_schedule=fake_send)
        with patch.object(IRIS,"SOURCE",stub):
            for data in (
                {"approved":True,"expected_sender":"alex@lanjingchemical.com",
                 "external_id":"EML-FAKE","request_hash":"a"*64},
                {"approved":False,"expected_sender":IRIS.EMAIL,
                 "external_id":"EML-FAKE","request_hash":"a"*64},
                {"approved":True,"expected_sender":IRIS.EMAIL,
                 "external_id":"EML-FAKE","request_hash":"bad"},
            ):
                result=asyncio.run(IRIS.outbound(self.fake_request("/email/send",data)))
                self.assertEqual(result.status_code,403)
            forged=asyncio.run(IRIS.outbound(self.fake_request("/email/send",{
                "approved":True,"expected_sender":IRIS.EMAIL,
                "external_id":"EML-FAKE","request_hash":"a"*64})))
            self.assertEqual(forged.status_code,403)
            exact={"approved":True,"expected_sender":IRIS.EMAIL,
                "external_id":approved['id'],"request_hash":approved['content_hash'],
                "to":approved['to_addr'],"cc":"","subject":approved['subject'],
                "body":approved['body_text'],"html":approved['body_html'],
                "attachments":[],"in_reply_to":"","references":[]}
            modified=dict(exact,body="Unauthorized substitution")
            denied=asyncio.run(IRIS.outbound(self.fake_request('/email/send',modified)))
            self.assertEqual(denied.status_code,403)
            # The old unsigned route is now intentionally disabled even if
            # the original approval proof itself is valid.
            self.assertTrue(IRIS.PROOF.verify_live(IRIS.CRM_DB,exact,mode="send")["ok"])
            passed=asyncio.run(IRIS.outbound(self.fake_request("/email/send",exact)))
            self.assertEqual(passed.status_code,403)

    def test_iris_channel_connection_does_not_probe_alex_port(self):
        # A bridge probe is now allowed only after the own-account
        # transport profile has been explicitly commissioned.
        self.authorize()
        def reply(request):
            self.assertEqual(request.url.port,4193)
            return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                 "mailbox_id":IRIS.EMAIL,"account_isolated":True,"port":4193,
                 "read_only":True,"outbound_enabled":False})
        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            result=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertTrue(result["identity_verified"])
        self.assertFalse(result["outbound_approved"])
        self.assertEqual(result["state"],"connected_awaiting_outbound_authorization")

    def test_alex_or_fake_mail_health_cannot_impersonate_iris(self):
        self.authorize()
        def reply(request):
            return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                 "mailbox_id":"alex@lanjingchemical.com","account_isolated":True,"port":4193})
        with httpx.Client(transport=httpx.MockTransport(reply)) as client:
            result=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertFalse(result["identity_verified"])

    def test_disabled_config_never_imports_or_opens_email_service(self):
        with patch.dict(os.environ,{"IRIS_MAIL_BRIDGE_LIVE":"0"}):
            with self.assertRaises(RuntimeError):IRIS._startup_config()

    def test_mock_imap_smtp_auth_never_sends(self):
        script=Path(__file__).resolve().parents[1]/"scripts/setup_iris_email_mcp.py"
        spec=importlib.util.spec_from_file_location("iris_email_setup_test_module",script)
        setup=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        imap=MagicMock();imap.list.return_value=("OK",[b"Inbox"])
        smtp=MagicMock();smtp.noop.return_value=(250,b"OK")
        result=setup.verify(IRIS.EMAIL,"fixture-password",
            imap_cls=lambda *a,**k:imap,smtp_cls=lambda *a,**k:smtp)
        self.assertTrue(result["ok"])
        self.assertFalse(result["mail_sent"])
        self.assertFalse(result["crm_changed"])
        imap.append.assert_not_called()
        smtp.sendmail.assert_not_called()
        smtp.send_message.assert_not_called()
        self.assertNotIn("fixture-password",json.dumps(result))


if __name__=="__main__":unittest.main()
