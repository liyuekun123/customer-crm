"""M6-94 generic employee mailbox health and read-only inbox via bound port.

No real transport, no SMTP, no customer mutation; temporary SQLite only.
"""
from __future__ import annotations
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import httpx
from fastapi import HTTPException
import multi_sales_formal_channels as CHANNELS
import multi_sales_mailbox as MAIL


class GenericEmployeeChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m694_fake_channels_")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"test.db"
        self.conn=sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        self.uid="usr_m694_sue"
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
         VALUES(?,'sue@lanjingchemical.com','Sue Synthetic','sales','active')""",
         (self.uid,))
        self.conn.execute("""INSERT INTO channel_accounts(
         id,company_id,channel,address_normalized,enabled,verification_status)
         VALUES('mail_sue_m694','LANJING','email','sue@lanjingchemical.com',0,'verified')""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
         user_id,account_id,permission,is_default,active)
         VALUES(?,'mail_sue_m694','owner',1,1)""",(self.uid,))
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(
         mailbox_account_id,status,transport_key)
         VALUES('mail_sue_m694','ready','http://127.0.0.1:4201')""")
        self.conn.commit()
        self.env=patch.dict(os.environ,{"CRM_EMPLOYEE_MAIL_BRIDGE_PORTS":"4193,4201"})
        self.env.start();self.addCleanup(self.env.stop)

    def bridge(self,port=4201,mailbox="sue@lanjingchemical.com",
               account_isolated=True,read_only=True,outbound_enabled=False):
        def responder(request):
            self.assertEqual(request.url.port,4201)
            if request.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING","mailbox_id":mailbox,
                    "account_isolated":account_isolated,"port":port,
                    "read_only":read_only,"outbound_enabled":outbound_enabled})
            self.assertEqual(request.url.path,"/imap/history-search")
            return httpx.Response(200,json={"ok":True,"items":[{
                "uid":"fake-10","date":"2026-11-02",
                "from_addr":"fakebuyer@example.test","subject":"Fictional order",
                "body":"PRIVATE MESSAGE MUST NEVER LEAK",
                "attachments":["private-file.jpg"]}]})
        return httpx.MockTransport(responder)

    def test_third_employee_own_mailbox_port_health_no_smtp_authorization(self):
        with httpx.Client(transport=self.bridge()) as client:
            result=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertEqual(result["bridge_port"],4201)
        self.assertTrue(result["bridge_reachable"])
        self.assertTrue(result["identity_verified"])
        self.assertFalse(result["outbound_approved"])
        self.assertEqual(result["state"],"connected_awaiting_outbound_authorization")
        self.assertEqual(self.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='mail_sue_m694'"
        ).fetchone()[0],0)
        # Misleading outbound=true can never authorize a new sales employee.
        with httpx.Client(transport=self.bridge(
                read_only=False,outbound_enabled=True)) as client:
            flagged=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertFalse(flagged["outbound_approved"])
        self.assertFalse(flagged["identity_verified"])
        self.assertEqual(flagged["state"],"independent_sender_identity_mismatch")
        with httpx.Client(transport=self.bridge(read_only=False)) as client:
            inbound_not_readonly=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertFalse(inbound_not_readonly["identity_verified"])

    def test_inbox_preview_new_employee_only_headers_and_no_cursor_changes(self):
        t=MAIL.EmailAccountTransport(transport=self.bridge(),allowed_ports={4201})
        result=CHANNELS.inbox_headers(self.path,self.uid,limit=3,transport=t)
        self.assertEqual(result["account"],"sue@lanjingchemical.com")
        self.assertEqual(result["items"][0]["subject"],"Fictional order")
        self.assertNotIn("body",str(result))
        self.assertNotIn("PRIVATE MESSAGE MUST NEVER LEAK",str(result))
        self.assertEqual(result["cursor_advanced"],False)
        self.assertFalse(result["business_actions_started"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_account_sync_cursors").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_health_mailbox_mismatch_and_nonisolated_bridge_never_verified(self):
        for overrides in (
          {"mailbox":"iris@lanjingchemical.com"},
          {"mailbox":"alex@lanjingchemical.com"},
          {"account_isolated":False},{"port":4193},{"port":4192}):
            with self.subTest(overrides=overrides):
                with httpx.Client(transport=self.bridge(**overrides)) as client:
                    result=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
                self.assertFalse(result["identity_verified"])
                self.assertFalse(result["outbound_approved"])

    def test_invalid_or_foreign_config_never_probes_a_network(self):
        for endpoint in (
            "http://127.0.0.1:4192","http://127.0.0.1:4191",
            "http://public.example:4201","https://127.0.0.1:4201",
            "http://127.0.0.1:4202","http://127.0.0.1:4201/secret"):
            with self.subTest(endpoint=endpoint):
                self.conn.execute("UPDATE mailbox_transport_profiles SET transport_key=? WHERE mailbox_account_id='mail_sue_m694'",(endpoint,))
                self.conn.commit()
                def network_must_not_run(request):
                    self.fail("A forbidden employee bridge URL was contacted")
                with httpx.Client(transport=httpx.MockTransport(network_must_not_run)) as client:
                    state=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
                self.assertFalse(state["identity_verified"])
                t=MAIL.EmailAccountTransport(
                    transport=httpx.MockTransport(network_must_not_run),allowed_ports={4201})
                with self.assertRaises(HTTPException) as err:
                    CHANNELS.inbox_headers(self.path,self.uid,transport=t)
                self.assertEqual(err.exception.status_code,409)

    def test_shared_bridge_between_two_employees_denied(self):
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
           VALUES('usr_mock_iris_m694','iris@lanjingchemical.com','Iris Synthetic','sales','active')""")
        self.conn.execute("""INSERT INTO channel_accounts(
           id,company_id,channel,address_normalized,enabled,verification_status)
           VALUES('mail_iris_m694','LANJING','email','iris@lanjingchemical.com',0,'verified')""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
           user_id,account_id,permission,is_default,active)
           VALUES('usr_mock_iris_m694','mail_iris_m694','owner',1,1)""")
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(
           mailbox_account_id,status,transport_key)
           VALUES('mail_iris_m694','ready','http://127.0.0.1:4201')""")
        self.conn.commit()
        def never(_request):self.fail("Shared bridge should never be contacted")
        with httpx.Client(transport=httpx.MockTransport(never)) as client:
            state=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertFalse(state["identity_verified"])
        with self.assertRaises(HTTPException):
            CHANNELS.inbox_headers(self.path,self.uid,transport=MAIL.EmailAccountTransport(
                transport=httpx.MockTransport(never),allowed_ports={4201}))
        # Aliasing the same loopback port through 'localhost' must not evade
        # the one-mailbox-per-bridge check.
        self.conn.execute("""UPDATE mailbox_transport_profiles SET
            transport_key='http://localhost:4201' WHERE mailbox_account_id='mail_iris_m694'""")
        self.conn.commit()
        with httpx.Client(transport=httpx.MockTransport(never)) as client:
            result=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertFalse(result["identity_verified"])

    def test_invalid_global_allowlist_fails_closed_without_network(self):
        def forbidden(_request):self.fail("Malformed allowlist must never cause a health request")
        with patch.dict(os.environ,{"CRM_EMPLOYEE_MAIL_BRIDGE_PORTS":"4192,4201"}):
            with httpx.Client(transport=httpx.MockTransport(forbidden)) as client:
                self.assertFalse(CHANNELS.mailbox_connection(
                    self.path,self.uid,client=client)["identity_verified"])
            with self.assertRaises(HTTPException):
                CHANNELS.inbox_headers(self.path,self.uid,transport=MAIL.EmailAccountTransport(
                    transport=httpx.MockTransport(forbidden),allowed_ports={4201}))

    def test_wa_staging_is_generic_and_keeps_sender_disabled(self):
        result=CHANNELS.stage_whatsapp(self.path,self.uid,
            CHANNELS.WAStageIn(phone="+447700900999"))
        self.assertTrue(result["registered"])
        self.assertFalse(result["can_send"])
        ready=CHANNELS.readiness(self.path,self.uid)
        self.assertEqual(ready["whatsapp"]["phone"],"+447700900999")
        self.assertFalse(ready["whatsapp"]["can_send"])
        self.assertFalse(ready["email"]["can_send"])
        own=self.conn.execute("""SELECT c.enabled,c.verification_status
            FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id
            WHERE b.user_id=? AND c.channel='whatsapp'""",(self.uid,)).fetchone()
        self.assertEqual(tuple(own),(0,"unverified"))

    def test_suspended_employee_or_inactive_mailbox_denied(self):
        self.conn.execute("UPDATE user_channel_bindings SET active=0 WHERE account_id='mail_sue_m694'")
        self.conn.commit()
        with httpx.Client(transport=self.bridge()) as client:
            result=CHANNELS.mailbox_connection(self.path,self.uid,client=client)
        self.assertFalse(result["identity_verified"])
        with self.assertRaises(HTTPException):
            CHANNELS.inbox_headers(self.path,self.uid,transport=MAIL.EmailAccountTransport(
                transport=self.bridge(),allowed_ports={4201}))
        self.conn.execute("UPDATE user_channel_bindings SET active=1 WHERE account_id='mail_sue_m694'")
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",(self.uid,))
        self.conn.commit()
        with self.assertRaises(HTTPException):
            CHANNELS.mailbox_connection(self.path,self.uid)


if __name__=="__main__":unittest.main()
