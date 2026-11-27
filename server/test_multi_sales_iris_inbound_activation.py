"""Temporary DB and fake 4193 HTTP: Iris inbound connection is strictly scoped."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx
import db
import multi_sales_iris_inbound_activation as ACT
import multi_sales_formal_channels as CH
import multi_sales_mailbox as MAIL


class IrisInboundBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='iris_inbound_mock_')
        self.addCleanup(self.tmp.cleanup)
        self.conn=sqlite3.connect(Path(self.tmp.name)/'crm.sqlite')
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute('PRAGMA foreign_keys=ON')
        db.init_db(self.conn)
        self.uid='usr_mock_iris'
        self.conn.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES(?,'iris@lanjingchemical.com','Mock Iris','sales','active')",(self.uid,))
        self.conn.execute("INSERT INTO channel_accounts(id,company_id,channel,address_normalized,verification_status,enabled) VALUES('mail_mock','LANJING','email','iris@lanjingchemical.com','unverified',0)")
        self.conn.execute("INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active) VALUES(?,'mail_mock','owner',1,0)",(self.uid,))
        self.conn.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,status) VALUES('mail_mock','unconfigured')")
        self.conn.commit()

    def health(self,**change):
        values=dict(ok=True,company_id='LANJING',mailbox_id=ACT.EMAIL,
            service='lanjing-iris-email-mcp',account_isolated=True,port=4193,
            scheduler_running=True,outbound_enabled=False,read_only=True)
        values.update(change)
        return httpx.MockTransport(lambda req:httpx.Response(200,json=values))

    def test_identity_mismatch_and_unexpected_outbound_fail_closed(self):
        for changes in ({'mailbox_id':'alex@lanjingchemical.com'},
                        {'account_isolated':False},{'port':4192},
                        {'outbound_enabled':True},{'read_only':False}):
            with self.assertRaises(ACT.InboundActivationError):
                ACT.check_bridge(transport=self.health(**changes))

    def test_inbound_only_binds_verified_identity_no_send(self):
        evidence=ACT.check_bridge(transport=self.health())
        with self.assertRaises(ACT.InboundActivationError):
            ACT.activate(self.conn,credential_present=False,bridge_evidence=evidence)
        result=ACT.activate(self.conn,credential_present=True,bridge_evidence=evidence)
        self.conn.commit()
        self.assertTrue(result['inbound_ready'])
        self.assertFalse(result['outbound_enabled'])
        details=self.conn.execute("""SELECT c.enabled,c.verification_status,b.active,p.status,p.transport_key
         FROM channel_accounts c JOIN user_channel_bindings b ON b.account_id=c.id
         JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id WHERE c.id='mail_mock'""").fetchone()
        self.assertEqual(tuple(details),(0,'verified',1,'ready',ACT.ENDPOINT))
        self.assertEqual(self.conn.execute('select count(*) from email_outbox').fetchone()[0],0)
        self.assertTrue(ACT.activate(self.conn,credential_present=True,bridge_evidence=evidence)['already_bound'])

    def test_alex_endpoint_reuse_not_allowed(self):
        self.conn.execute("INSERT INTO channel_accounts(id,company_id,channel,address_normalized) VALUES('mail_other','LANJING','email','other@lanjingchemical.com')")
        self.conn.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status) VALUES('mail_other',?,'ready')",(ACT.ENDPOINT,))
        self.conn.commit()
        with self.assertRaises(ACT.InboundActivationError):
            ACT.activate(self.conn,credential_present=True,bridge_evidence={'identity_verified':True})

    def test_inbox_preview_reads_only_iris_and_does_not_advance_cursor(self):
        ACT.activate(self.conn,credential_present=True,
                     bridge_evidence={'identity_verified':True})
        self.conn.commit()
        def respond(request):
            self.assertEqual(request.url.port,4193)
            if request.url.path=='/health':
                return httpx.Response(200,json={'ok':True,'company_id':'LANJING',
                    'mailbox_id':ACT.EMAIL,'read_only':True})
            self.assertEqual(request.url.path,'/imap/history-search')
            return httpx.Response(200,json={'ok':True,'items':[
                {'uid':'1','subject':'Mock purchase request','from_addr':'mock@example.test',
                 'date':'2026-10-30','body':'sensitive body must not be returned'}]})
        t=MAIL.EmailAccountTransport(transport=httpx.MockTransport(respond),allowed_ports={4193})
        first=CH.inbox_headers(Path(self.tmp.name)/'crm.sqlite',self.uid,limit=10,transport=t)
        self.assertEqual(first['items'][0]['subject'],'Mock purchase request')
        self.assertNotIn('body',first['items'][0])
        self.assertTrue(first['cursor_advanced'] is False)
        self.assertEqual(self.conn.execute('select count(*) from email_account_sync_cursors').fetchone()[0],0)
        self.assertEqual(self.conn.execute('select count(*) from email_outbox').fetchone()[0],0)


if __name__=='__main__':unittest.main()
