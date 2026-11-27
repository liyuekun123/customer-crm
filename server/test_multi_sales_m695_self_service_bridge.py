"""M6-95 employee self-service read-only bridge onboarding, fake DB/HTTP only."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from fastapi import HTTPException

import db
import multi_sales_formal_channels as CH


class SelfServiceEmailBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m695_fake_bridge_")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"test.sqlite"
        self.conn=sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.uid="usr_m695_sue"
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
           VALUES(?,'sue@lanjingchemical.com','Synthetic Sue','sales','active')""",(self.uid,))
        self.conn.execute("""INSERT INTO channel_accounts(id,company_id,channel,
            address_normalized,verification_status,enabled)
            VALUES('mail_sue_m695','LANJING','email','sue@lanjingchemical.com','unverified',0)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(user_id,account_id,
            permission,is_default,active) VALUES(?,'mail_sue_m695','owner',1,1)""",(self.uid,))
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(mailbox_account_id,status)
            VALUES('mail_sue_m695','unconfigured')""")
        self.conn.commit()
        self.port=4200
        self.env=patch.dict(os.environ,{"CRM_EMPLOYEE_MAIL_BRIDGE_PORTS":"4193,4200,4201"})
        self.env.start();self.addCleanup(self.env.stop)

    def mock(self,*,sender="sue@lanjingchemical.com",port=4200,
             read_only=True,outbound=False,isolated=True,imap_ok=True):
        def handler(req):
            self.assertEqual(req.url.port,4200)
            if req.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING","mailbox_id":sender,
                    "account_isolated":isolated,"port":port,
                    "read_only":read_only,"outbound_enabled":outbound})
            self.assertEqual(req.url.path,"/imap/history-search")
            return httpx.Response(200,json={"ok":imap_ok,
                "items":[] if imap_ok else None})
        return httpx.MockTransport(handler)

    def connect(self,**values):
        transport=self.mock(**values)
        return CH.connect_email_bridge(self.path,self.uid,
            CH.EmailBridgeConnectIn(port=self.port),transport=transport)

    def test_connect_then_preview_disallowed_for_send_and_disconnect(self):
        result=self.connect()
        self.assertTrue(result["inbound_ready"])
        self.assertFalse(result["outbound_approved"])
        self.assertFalse(result["email_sent"])
        self.assertFalse(result["credentials_stored"])
        record=self.conn.execute("""SELECT c.enabled,c.verification_status,b.active,
                    p.status,p.transport_key
                    FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id
                    JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
                    WHERE c.id='mail_sue_m695'""").fetchone()
        self.assertEqual(tuple(record),(0,"verified",1,"ready","http://127.0.0.1:4200"))
        self.assertFalse(CH.readiness(self.path,self.uid)["email"]["can_send"])
        with self.assertRaises(HTTPException) as error:
            self.connect()
        self.assertEqual(error.exception.status_code,409)
        disabled=CH.disconnect_email_bridge(self.path,self.uid)
        self.assertTrue(disabled["changed"])
        self.assertFalse(disabled["outbound_approved"])
        row=self.conn.execute("""SELECT c.enabled,c.verification_status,p.status,p.transport_key
           FROM channel_accounts c JOIN mailbox_transport_profiles p
           ON p.mailbox_account_id=c.id WHERE c.id='mail_sue_m695'""").fetchone()
        self.assertEqual(tuple(row),(0,"unverified","unconfigured",None))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(CH.disconnect_email_bridge(self.path,self.uid)["changed"],False)
        events=self.conn.execute("""SELECT event_type FROM crm_sales_onboarding_audit
            WHERE subject_user_id=?""",(self.uid,)).fetchall()
        self.assertEqual([r[0] for r in events],[
            "self_service_inbound_bridge_verified","self_service_inbound_bridge_disconnected"])

    def test_disconnected_bridge_only_reopens_after_explicit_employee_request(self):
        import multi_sales_employee_imap_m696 as SERVICE
        self.connect()
        CH.disconnect_email_bridge(self.path,self.uid)
        with self.assertRaises(SERVICE.BridgeRefused):
            SERVICE.check_owner(self.path,self.uid,"mail_sue_m695",4200)
        permit=CH.request_email_reconnect(self.path,self.uid)
        self.assertTrue(permit["ok"])
        self.assertFalse(permit["outbound_approved"])
        self.assertFalse(permit["inbound_ready"])
        self.assertTrue(CH.request_email_reconnect(self.path,self.uid)["already_requested"])
        self.assertEqual(SERVICE.check_owner(self.path,self.uid,
            "mail_sue_m695",4200)["mailbox_id"],"sue@lanjingchemical.com")
        connected=self.connect()
        self.assertTrue(connected["inbound_ready"])
        self.assertFalse(connected["outbound_approved"])
        with self.assertRaises(HTTPException) as error:
            CH.request_email_reconnect(self.path,self.uid)
        self.assertEqual(error.exception.status_code,409)

    def test_reconnect_request_requires_previous_disconnect_and_active_sales(self):
        with self.assertRaises(HTTPException):
            CH.request_email_reconnect(self.path,self.uid)
        self.connect()
        CH.disconnect_email_bridge(self.path,self.uid)
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",(self.uid,))
        self.conn.commit()
        with self.assertRaises(HTTPException) as error:
            CH.request_email_reconnect(self.path,self.uid)
        self.assertEqual(error.exception.status_code,403)

    def test_disconnecting_again_cancels_outstanding_reconnect_authorization(self):
        import multi_sales_employee_imap_m696 as SERVICE
        self.connect()
        CH.disconnect_email_bridge(self.path,self.uid)
        CH.request_email_reconnect(self.path,self.uid)
        SERVICE.check_owner(self.path,self.uid,"mail_sue_m695",4200)
        canceled=CH.disconnect_email_bridge(self.path,self.uid)
        self.assertTrue(canceled["changed"])
        with self.assertRaises(SERVICE.BridgeRefused):
            SERVICE.check_owner(self.path,self.uid,"mail_sue_m695",4200)

    def test_foreign_identity_or_unsafe_bridge_never_activates_mailbox(self):
        for invalid in (
            {"sender":"alex@lanjingchemical.com"},
            {"sender":"iris@lanjingchemical.com"},
            {"port":4193},{"read_only":False},{"outbound":True},
            {"isolated":False},{"imap_ok":False}):
            with self.subTest(invalid=invalid):
                with self.assertRaises(HTTPException):
                    self.connect(**invalid)
                p=self.conn.execute("SELECT status,transport_key FROM mailbox_transport_profiles WHERE mailbox_account_id='mail_sue_m695'").fetchone()
                self.assertEqual(tuple(p),("unconfigured",None))

    def test_readonly_loopback_pool_never_probes_alex_or_unapproved_port(self):
        for port in (4191,4192,4193,4216,65535):
            with self.subTest(port=port):
                try:payload=CH.EmailBridgeConnectIn(port=port)
                except Exception:continue
                def never(req):self.fail("Bad port contacted network")
                with self.assertRaises((HTTPException,CH.MAIL.MailboxIdentityError)):
                    CH.connect_email_bridge(self.path,self.uid,payload,
                        transport=httpx.MockTransport(never))
        self.assertTrue(4200 in CH._employee_bridge_ports())
        self.assertFalse(4192 in CH._employee_bridge_ports())

    def test_reserved_pool_without_manual_per_employee_config(self):
        with patch.dict(os.environ,{},clear=False):
            os.environ.pop("CRM_EMPLOYEE_MAIL_BRIDGE_PORTS",None)
            ports=CH._employee_bridge_ports()
            self.assertIn(4193,ports)
            self.assertIn(4200,ports)
            self.assertIn(4215,ports)
            self.assertNotIn(4192,ports)

    def test_conflicting_port_rejected_before_mutation(self):
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
          VALUES('usr_m695_bob','bob@lanjingchemical.com','Synthetic Bob','sales','active')""")
        self.conn.execute("""INSERT INTO channel_accounts(id,company_id,channel,
          address_normalized,verification_status,enabled)
          VALUES('mail_m695_bob','LANJING','email','bob@lanjingchemical.com','verified',0)""")
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(mailbox_account_id,status,transport_key)
          VALUES('mail_m695_bob','ready','http://localhost:4200')""")
        self.conn.commit()
        with self.assertRaises(HTTPException):
            self.connect()
        self.assertEqual(self.conn.execute(
            "SELECT status FROM mailbox_transport_profiles WHERE mailbox_account_id='mail_sue_m695'").fetchone()[0],
            "unconfigured")

    def test_suspended_employee_cannot_self_connect_or_disconnect(self):
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",(self.uid,))
        self.conn.commit()
        with self.assertRaises(HTTPException) as error:self.connect()
        self.assertEqual(error.exception.status_code,403)
        with self.assertRaises(HTTPException) as error:CH.disconnect_email_bridge(self.path,self.uid)
        self.assertEqual(error.exception.status_code,403)

    def test_disconnect_rejects_existing_approved_or_scheduled_email(self):
        self.connect()
        self.conn.execute("""INSERT INTO customers(id,name,owner_user_id)
             VALUES('CUS-M695-FAKE','Fictional Buyer',?)""",(self.uid,))
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,mailbox_account_id,
            sales_owner_user_id,status,approval_status)
            VALUES('EML-M695-FAKE','CUS-M695-FAKE','mail_sue_m695',?,'scheduled','approved')""",
            (self.uid,))
        self.conn.commit()
        with self.assertRaises(HTTPException) as err:
            CH.disconnect_email_bridge(self.path,self.uid)
        self.assertEqual(err.exception.status_code,409)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM mailbox_transport_profiles WHERE mailbox_account_id='mail_sue_m695'").fetchone()[0],
            "ready")

    def test_whatsapp_connection_reports_registered_not_logged_in(self):
        result=CH.whatsapp_connection(self.path,self.uid)
        self.assertFalse(result["registered"])
        self.assertFalse(result["outbound_approved"])
        staged=CH.stage_whatsapp(self.path,self.uid,CH.WAStageIn(phone="+447700900123"))
        self.assertTrue(staged["registered"])
        result=CH.whatsapp_connection(self.path,self.uid)
        self.assertTrue(result["registered"])
        self.assertEqual(result["state"],"waiting_for_independent_whatsapp_bridge")
        self.assertFalse(result["identity_verified"])
        self.assertFalse(result["outbound_approved"])

    def test_whatsapp_readonly_health_checks_account_and_queue_without_send(self):
        CH.stage_whatsapp(self.path,self.uid,CH.WAStageIn(phone="+447700900123"))
        id_=self.conn.execute("""SELECT c.id FROM channel_accounts c
          JOIN user_channel_bindings b ON b.account_id=c.id
          WHERE b.user_id=? AND c.channel='whatsapp'""",(self.uid,)).fetchone()[0]
        self.conn.execute("""UPDATE whatsapp_transport_profiles
          SET status='ready',bridge_id='http://127.0.0.1:41740',
              queue_namespace='M695-SUE-PRIVATE' WHERE wa_account_id=?""",(id_,))
        self.conn.commit()
        for sender,queue,expected in [
            ("+447700900123","M695-SUE-PRIVATE",True),
            ("+447700900999","M695-SUE-PRIVATE",False),
            ("+447700900123","OTHER-QUEUE",False)]:
            def respond(request):
                self.assertEqual(str(request.url),"http://127.0.0.1:41740/health")
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING","queue_id":queue,
                    "account_phone":sender})
            with httpx.Client(transport=httpx.MockTransport(respond)) as client:
                result=CH.whatsapp_connection(self.path,self.uid,client=client)
            self.assertEqual(result["identity_verified"],expected)
            self.assertFalse(result["outbound_approved"])
        self.assertEqual(self.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id=?",(id_,)).fetchone()[0],0)


if __name__=="__main__":unittest.main()
