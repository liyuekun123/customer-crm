"""Fully synthetic no-business-write tests for rule-hit audit and freshness."""
import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import lanjing_unified_mail_gate as GATE
import lanjing_mail_gate_audit as AUDIT
import lanjing_mail_gate_event_log as EVENTS
import router_admin_mail_gate as ROUTER


class RuleHitAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'rule_hits'
        self.now=dt.datetime(2026,11,23,22,0,tzinfo=EVENTS.TZ)
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO customers(id,name,status,excluded,owner_user_id) VALUES"
                          "('CUS-SYN-NEW','Synthetic Polymers','待开发',0,'usr_alex')")
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,is_do_not_send,"
                          "verify_result,email_mx) VALUES"
                          "('CON-SYN','CUS-SYN-NEW','buyer@fictional.test',0,'通过',1)")
        self.conn.execute("INSERT INTO products(code,name,category) VALUES"
                          "('AO-168','AO-168','antioxidant')")
        self.row={'id':'EML-SYN','customer_id':'CUS-SYN-NEW',
                  'contact_id':'CON-SYN','to_addr':'buyer@fictional.test',
                  'subject':'Antioxidant AO-168 supply','body_text':'We supply AO-168.',
                  'body_html':'<p>We supply AO-168.</p>',
                  'attachments_json':'[]','references_json':'[]'}
        self.conn.commit()

    def test_snapshot_changes_when_body_evidence_and_rule_change(self):
        key=GATE.factual_review_key(self.conn,self.row)
        self.assertEqual(key,GATE.factual_review_key(self.conn,self.row))
        self.assertNotEqual(key,GATE.factual_review_key(
            self.conn,{**self.row,'body_text':'We supply AO-1010.'}))
        self.conn.execute("INSERT INTO products(code,name) VALUES('AO-1010','AO-1010')")
        refreshed=GATE.factual_review_key(self.conn,self.row)
        self.assertNotEqual(key,refreshed)
        self.conn.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-SYN'")
        self.assertNotEqual(refreshed,GATE.factual_review_key(self.conn,self.row))
        with patch.object(GATE,'VERSION','lanjing-unified-mail-gate-v2-test'):
            self.assertNotEqual(GATE.factual_review_key(self.conn,self.row),refreshed)

    def test_actual_refusal_is_private_paged_and_redacts_mailbox(self):
        findings=AUDIT.classify_preflight([
            '联系人 buyer@fictional.test 已禁止发送'],row=self.row,stage='approval')
        evidence=GATE.factual_review_key(self.conn,self.row)
        self.assertTrue(EVENTS.record(findings,row=self.row,stage='approval',
                        root=self.root,at=self.now,evidence_revision=evidence))
        self.assertTrue(EVENTS.record(findings,row=self.row,stage='send',
                        root=self.root,at=self.now,evidence_revision=evidence))
        self.assertEqual((self.root/'20261123.jsonl').stat().st_mode&0o777,0o600)
        first=EVENTS.snapshot(root=self.root,now=self.now,page_size=1)
        self.assertEqual((first['total'],first['pages'],len(first['rows'])),(2,2,1))
        self.assertEqual(first['rows'][0]['evidence_revision'],evidence)
        self.assertNotIn('buyer@fictional.test',str(first['rows']))
        self.assertEqual(EVENTS.snapshot(root=self.root,now=self.now,
                         search='G02')['total'],2)
        self.assertEqual(EVENTS.snapshot(root=self.root,now=self.now,
                         search='unrelated')['total'],0)

    def test_retention_preview_read_only_and_admin_authorization(self):
        findings=AUDIT.classify_preflight(['邮箱无MX'],row=self.row)
        self.assertFalse(EVENTS.production_enabled())
        self.assertFalse(EVENTS.record(findings,row=self.row,stage='preview'))
        self.assertTrue(EVENTS.record(findings,row=self.row,stage='approval',
            root=self.root,at=self.now-dt.timedelta(days=8)))
        self.assertTrue(EVENTS.record(findings,row=self.row,stage='approval',
            root=self.root,at=self.now))
        self.assertFalse((self.root/'20261115.jsonl').exists())
        before=(self.root/'20261123.jsonl').read_bytes()
        self.assertEqual(EVENTS.snapshot(root=self.root,now=self.now)['total'],1)
        self.assertEqual((self.root/'20261123.jsonl').read_bytes(),before)
        with patch.object(ROUTER.ADMIN,'_admin',return_value='usr_admin') as auth,\
             patch.object(ROUTER.EVENTS,'snapshot',return_value={
               'ok':True,'rows':[],'total':0}):
            response=ROUTER.list_mail_gate_hits(object())
        auth.assert_called_once()
        self.assertEqual(response.status_code,200)

