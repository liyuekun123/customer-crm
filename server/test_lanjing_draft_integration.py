"""Real isolated SQLite + HTTP route integration; no mail transport."""
import sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import router_lanjing as ROUTES
import lanjing_draft_service as D

class IsolatedDraftIntegration(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  self.path=Path(self.temp.name)/'lanjing_crm.db'
  with sqlite3.connect(self.path) as c:
   c.execute('CREATE TABLE customers(id TEXT PRIMARY KEY,excluded INTEGER)')
   c.execute("INSERT INTO customers VALUES('CUS-1',0)")
   c.execute('CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT,legacy_customer_id TEXT)')
   c.execute("INSERT INTO lanjing_history_links VALUES('CUS-1','CUS-0001')")
   c.execute('CREATE TABLE email_outbox(id TEXT)')
  app=FastAPI();app.include_router(ROUTES.router);self.client=TestClient(app)
  self.gateway=patch.object(ROUTES,'_require_gateway');self.gateway.start();self.addCleanup(self.gateway.stop)
  self.work=patch.object(D,'WORK',self.path);self.work.start();self.addCleanup(self.work.stop)
  self.history=patch.object(D,'history',return_value={'contact_eligibility':'verify_new_company_contact_rights','historical_only':{'excluded':False},'restrictions':[]});self.history.start();self.addCleanup(self.history.stop)
 def test_http_save_edit_review_and_no_outbox(self):
  payload={'customer_id':'CUS-1','recipient':'buyer@example.com','subject':'Hello','body':'From Qingdao Lanjing Chemical'}
  response=self.client.post('/api/lanjing/first-touch-drafts',json=payload)
  self.assertEqual(response.status_code,200,response.text)
  draft_id=response.json()['id']
  payload.update({'draft_id':draft_id,'subject':'Updated'})
  response=self.client.post('/api/lanjing/first-touch-drafts',json=payload)
  self.assertEqual(response.status_code,200,response.text)
  response=self.client.post(f'/api/lanjing/first-touch-drafts/{draft_id}/review')
  self.assertEqual(response.status_code,200,response.text)
  self.assertFalse(response.json()['sent'])
  with sqlite3.connect(self.path) as c:
   self.assertEqual(c.execute('SELECT subject,status FROM lanjing_first_touch_drafts').fetchone(),('Updated','reviewed'))
   self.assertEqual(c.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)
 def test_historical_block_prevents_save(self):
  with patch.object(D,'history',return_value={'contact_eligibility':'blocked','historical_only':{'excluded':False},'restrictions':[]}):
   response=self.client.post('/api/lanjing/first-touch-drafts',json={'customer_id':'CUS-1','recipient':'buyer@example.com','subject':'Intro','body':'Qingdao Lanjing Chemical'})
   self.assertEqual(response.status_code,409,response.text)
if __name__=='__main__':unittest.main()
