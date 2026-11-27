import sqlite3,tempfile,unittest
from unittest.mock import patch
from pathlib import Path
import lanjing_draft_service as D
from lanjing_workspace_service import WorkspaceError

class DraftTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.p=Path(self.tmp.name)/'lanjing_crm.db'
  with sqlite3.connect(self.p) as c:
   c.execute('CREATE TABLE customers(id TEXT PRIMARY KEY, excluded INTEGER)')
   c.executemany('INSERT INTO customers VALUES(?,?)',[('CUS-1',0),('CUS-2',1)])
   c.execute('CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT, legacy_customer_id TEXT)')
   c.execute("INSERT INTO lanjing_history_links VALUES('CUS-1','CUS-0001')")
  self.mock=patch.object(D,'history',return_value={'contact_eligibility':'verify_new_company_contact_rights','historical_only':{'excluded':False},'restrictions':[]});self.mock.start()
 def tearDown(self):self.mock.stop();self.tmp.cleanup()
 def test_save_edit_review_offline(self):
  x=D.save('CUS-1','buyer@example.com','Intro','Hello Qingdao Lanjing Chemical',path=self.p)
  self.assertFalse(x['sent']);self.assertFalse(x['queued'])
  y=D.save('CUS-1','buyer@example.com','Updated','Hello Qingdao Lanjing Chemical',path=self.p,draft_id=x['id'])
  self.assertEqual(y['status'],'draft')
  z=D.review(x['id'],path=self.p)
  self.assertEqual(z['status'],'reviewed');self.assertFalse(z['transport_enabled'])
 def test_block_excluded_and_legacy_brand(self):
  with self.assertRaises(WorkspaceError):D.save('CUS-2','','x','Qingdao Lanjing Chemical',path=self.p)
  with self.assertRaises(WorkspaceError):D.save('CUS-1','','x','Qingdao Lanjing Chemical luokechem.com',path=self.p)
 def test_review_requires_recipient(self):
  with self.assertRaises(WorkspaceError):D.save('CUS-1','','x','Qingdao Lanjing Chemical',path=self.p)
 def test_historical_address_block(self):
  with patch.object(D,'history',return_value={'contact_eligibility':'blocked','historical_only':{'excluded':False},'restrictions':[{'severity':'hard_block','channel':'email','address':'buyer@example.com'}]}):
   with self.assertRaises(WorkspaceError):D.save('CUS-1','buyer@example.com','x','Qingdao Lanjing Chemical',path=self.p)
if __name__=='__main__':unittest.main()
