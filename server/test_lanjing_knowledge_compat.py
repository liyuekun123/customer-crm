"""Regressions: old knowledge UI + new Lanjing API must coexist.

Never changes live Lanjing or Luoke SQLite databases.
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import app
import lanjing_workspace_service as WS
import lanjing_legacy_workspace_views as V
from customer_knowledge_service import history
from scripts.lj01_init_workspace import _create_work


class KnowledgeCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.test = tempfile.TemporaryDirectory(prefix='lanjing-api-regression-')
        self.addCleanup(self.test.cleanup)
        self.workfile = Path(self.test.name)/'sandbox_lanjing_test.db'
        # Start with a genuine empty-company fixture, not a live DB copy whose
        # customer population changes when the user expands their target pool.
        with sqlite3.connect(self.workfile) as conn:
            _create_work(conn)
        self.patcher = patch.object(WS,'WORK',self.workfile)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.web = TestClient(app.app,client=('127.0.0.1',8055))
        self.addCleanup(self.web.close)

    def test_original_knowledge_tab_routes_still_work(self):
        home=self.web.get('/api/workspaces')
        self.assertEqual(home.status_code,200)
        result=home.json()
        self.assertTrue(result['historical_company']['frozen'])
        self.assertEqual(result['shared_knowledge']['counts']['shared_customer_identity'],285)
        self.assertEqual(result['shared_knowledge']['counts']['shared_contact_reference'],452)
        self.assertEqual(result['shared_knowledge']['counts']['contact_restrictions'],152)
        search=self.web.get('/api/workspaces/knowledge/search',params={'q':'plexchem.com.sg'})
        self.assertEqual(search.status_code,200)
        self.assertEqual(search.json()['items'][0]['legacy_customer_id'],'CUS-0104')
        detail=self.web.get('/api/workspaces/knowledge/customers/CUS-0104')
        self.assertEqual(detail.status_code,200)
        self.assertEqual(detail.json()['lanjing_new_relation']['state'],'not_contacted')
        self.assertGreater(len(detail.json()['historical_evidence']),0)

    def test_new_company_can_add_new_candidate_without_inheriting_luoke(self):
        before=self.web.get('/api/lanjing/status').json()['totals']
        response=self.web.post('/api/lanjing/accounts',json={'identity_id':'KID:CUS-0006'})
        self.assertEqual(response.status_code,200,response.text)
        after=self.web.get('/api/lanjing/status').json()['totals']
        self.assertEqual(after['customers'],before['customers']+1)
        self.assertEqual(after['outbound_emails'],0)
        self.assertEqual(after['tasks'],0)
        self.assertEqual(after['quotes'],0)
        self.assertEqual(after['samples'],0)
        self.assertEqual(after['verified_first_touches'],0)
        account=response.json()['account']
        self.assertNotEqual(account['id'],'CUS-0006') # prevent old-ID ambiguity
        again=self.web.post('/api/lanjing/accounts',json={'identity_id':'KID:CUS-0006'})
        self.assertEqual(again.status_code,200)
        self.assertTrue(again.json()['existing'])
        self.assertEqual(self.web.get('/api/lanjing/status').json()['totals']['customers'],
                         before['customers']+1)

    def test_legacy_writes_still_locked_remote_gateway_restricted(self):
        result=self.web.post('/api/runtime-control',json={'automation_enabled':True})
        self.assertEqual(result.status_code,423)
        remote=TestClient(app.app,client=('198.51.100.17',3000))
        self.assertEqual(remote.get('/api/workspaces').status_code,403)
        self.assertEqual(remote.get('/api/shared-knowledge/status').status_code,403)
        self.assertEqual(remote.post('/api/lanjing/accounts',
                                    json={'identity_id':'KID:CUS-0104'}).status_code,403)

    def test_historical_manual_review_does_not_exclude_known_safe_country(self):
        key='KID:CUS-0003'
        fact=history(key)
        self.assertTrue(fact['restrictions'])
        response=self.web.post('/api/lanjing/accounts',json={'identity_id':key})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()['account']['status'],'待开发')
        self.assertFalse(response.json()['sending_enabled'])


if __name__=='__main__':
    unittest.main()
