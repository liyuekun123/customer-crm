"""Synthetic admin audit; prove counts/pagination and no database writes."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import lanjing_mail_gate_audit as AUDIT
import router_admin_mail_gate as ROUTER

class MailGateAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'synthetic.db'
        with sqlite3.connect(self.path) as c:
            c.execute('CREATE TABLE provider_copy_yield(customer_id TEXT,task_name TEXT,guard_version TEXT,last_outcome TEXT,reason TEXT,last_attempt_at TEXT,rejected_count INTEGER,attempt_count INTEGER,accepted_count INTEGER,drafted_count INTEGER)')
            c.execute('CREATE TABLE provider_call_audit(started_at TEXT)')
            c.execute('CREATE TABLE email_outbox(created_at TEXT,sent_at TEXT,status TEXT)')
            c.execute("INSERT INTO provider_copy_yield VALUES('CUS-SYN','first_touch','v0','provider_copy_rejected','asserted_unverified_customer_demand','2099-11-23 09:00:00',1,1,0,0)")
            c.execute("INSERT INTO provider_copy_yield VALUES('CUS-SYN2','followup','v1','approval_policy','缺少本人邮箱签名核验数据库连接','2099-11-23 10:00:00',1,2,1,0)")
            c.execute("INSERT INTO provider_call_audit VALUES('2099-11-23 09:00:00')")
            c.execute("INSERT INTO email_outbox VALUES('2099-11-23 12:00:00',NULL,'awaiting_approval')")
            c.commit()

    def test_snapshot_pagination_and_legacy_reason_integrity(self):
        with sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True) as c:
            c.row_factory=sqlite3.Row
            before=c.total_changes
            first=AUDIT.snapshot(c,days=30,page=1,page_size=1)
            second=AUDIT.snapshot(c,days=30,page=2,page_size=1)
            self.assertEqual(first['pages'],2)
            self.assertEqual(first['total'],2)
            self.assertEqual(first['rows'][0]['rule_id'],'G03-SENDER')
            self.assertEqual(second['rows'][0]['rule_id'],'LEGACY-RETIRED-STYLE')
            self.assertEqual(first['funnel']['provider_calls'],1)
            self.assertEqual(first['funnel']['current_pending_created_since'],1)
            self.assertEqual(c.total_changes,before)

    def test_admin_route_demands_verified_admin_and_stays_read_only(self):
        with patch.object(ROUTER.ADMIN,'_admin',return_value='usr_admin') as auth,\
             patch.object(ROUTER.SCOPE,'selected_db',return_value=self.path):
            response=ROUTER.list_mail_gates(SimpleNamespace(),page=1)
        auth.assert_called_once()
        self.assertIn('no-store',response.headers.get('cache-control',''))
        self.assertIn('CUS-SYN',response.body.decode())

    def test_preflight_classification_never_invents_unknown_evidence(self):
        row={'id':'EML-SYN','customer_id':'CUS-SYN'}
        findings=AUDIT.classify_preflight([
            '联系人已禁止发送',
            '型号不在澜晶现行可供应产品库：UV-9999',
            'approval/content_hash 已失效，请重新批准当前版本',
            'Unexpected free-text error without a known owner'],row=row)
        self.assertEqual(findings[0]['rule_id'],'G02-PREFLIGHT')
        self.assertEqual(findings[1]['rule_id'],'G04-PREFLIGHT')
        self.assertTrue(findings[0]['evidence_ref'])
        self.assertTrue(findings[0]['recovery'])
        self.assertEqual(findings[-1]['rule_id'],'UNMAPPED')
        self.assertTrue(all(x['decision']=='hard_stop' for x in findings))
