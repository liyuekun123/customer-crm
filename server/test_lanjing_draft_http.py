"""Offline HTTP gateway contract tests; never use production app startup or transport."""
import sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import router_lanjing as R
import lanjing_draft_service as D

class HttpDraftTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'lanjing_crm.db'
  with sqlite3.connect(self.path) as c:
   c.execute('CREATE TABLE customers(id TEXT PRIMARY KEY, excluded INTEGER)')
   c.execute("INSERT INTO customers VALUES('CUS-1',0)")
   c.execute('CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT,legacy_customer_id TEXT)')
   c.execute("INSERT INTO lanjing_history_links VALUES('CUS-1','CUS-0001')")
  self.mock=patch.object(D,'history',return_value={'contact_eligibility':'verify_new_company_contact_rights','historical_only':{'excluded':False},'restrictions':[]});self.mock.start()
  self.orig_save,self.orig_review=D.save,D.review
  self.save_patch=patch.object(D,'save',side_effect=lambda **kw:self.orig_save(path=self.path,**kw));self.save_patch.start()
  self.review_patch=patch.object(D,'review',side_effect=lambda id:self.orig_review(id,path=self.path));self.review_patch.start()
  app=FastAPI();app.include_router(R.router)
  self.client=TestClient(app,base_url='http://127.0.0.1',client=('127.0.0.1',49152))
 def tearDown(self):self.review_patch.stop();self.save_patch.stop();self.mock.stop();self.client.close();self.tmp.cleanup()
 def payload(self,**kwargs):
  return dict(customer_id='CUS-1',recipient='buyer@example.com',subject='Intro',body='Qingdao Lanjing Chemical new supplier introduction',**kwargs)
 def test_save_edit_review_isolated(self):
  r=self.client.post('/api/lanjing/first-touch-drafts',json=self.payload());self.assertEqual(r.status_code,200,r.text)
  draft=r.json();self.assertFalse(draft['sent']);self.assertFalse(draft['queued'])
  p=self.payload();p['draft_id']=draft['id'];p['subject']='Updated'
  r=self.client.post('/api/lanjing/first-touch-drafts',json=p);self.assertEqual(r.status_code,200,r.text)
  r=self.client.post('/api/lanjing/first-touch-drafts/'+draft['id']+'/review');self.assertEqual(r.status_code,200,r.text)
  self.assertFalse(r.json()['transport_enabled'])
  with sqlite3.connect(self.path) as c:self.assertEqual(c.execute('SELECT count(*) FROM lanjing_first_touch_drafts').fetchone()[0],1)
 def test_blocked_history_rejected(self):
  with patch.object(D,'history',return_value={'contact_eligibility':'blocked','historical_only':{'excluded':False},'restrictions':[]}):
   r=self.client.post('/api/lanjing/first-touch-drafts',json=self.payload());self.assertEqual(r.status_code,409)
 def test_remote_peer_denied(self):
  with TestClient(self.client.app,base_url='http://example.org',client=('203.0.113.10',4000)) as remote:
   r=remote.post('/api/lanjing/first-touch-drafts',json=self.payload());self.assertEqual(r.status_code,403)
if __name__=='__main__':unittest.main()
