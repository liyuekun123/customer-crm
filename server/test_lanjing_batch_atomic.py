"""LJ04 real SQLite transaction, audit and rollback tests."""
import sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import lanjing_batch_import as B

class BatchAtomic(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.db=Path(self.tmp.name)/'lanjing_crm.db'
  with sqlite3.connect(self.db) as c:
   c.execute('''CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT,norm_name TEXT,domain TEXT,country TEXT,customer_type TEXT,status TEXT,excluded INTEGER,exclude_reason TEXT,source_primary TEXT,source_ref TEXT,first_touch_at TEXT,last_touch_at TEXT,owner TEXT,created_at TEXT,updated_at TEXT)''')
   c.execute('''CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT UNIQUE,legacy_customer_id TEXT UNIQUE,shared_identity_id TEXT,verified_at TEXT,verified_by TEXT,linked_at TEXT)''')
   c.execute('''CREATE TABLE lanjing_knowledge_usage_log(customer_id TEXT,shared_identity_id TEXT,legacy_evidence_ref TEXT,action TEXT,used_at TEXT,reviewer TEXT)''')
   c.execute('CREATE TABLE email_outbox(id TEXT)')
   c.execute('CREATE TABLE sales_opportunities(id TEXT)')
 def facts(self,identity,**kwargs):
  n=identity.split('-')[-1]
  return {'company':{'legacy_customer_id':'CUS-'+n,'name':'Company '+n,'domain':'company'+n+'.example','country':'India','customer_type':'buyer'},'historical_only':{'excluded':n=='0002'},'restrictions':[],'historical_product_mentions':[],'evidence':[]}
 def rows(self,table):
  with sqlite3.connect(self.db) as c:return c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
 def test_atomic_success_audit_idempotent_and_holds(self):
  with patch.object(B,'history',side_effect=self.facts):
   first=B.import_selected(['KID:CUS-0001','KID:CUS-0002'],confirmed=True,dbfile=self.db)
   self.assertEqual((first['created'],first['existing']),(2,0))
   self.assertEqual(self.rows('customers'),2)
   self.assertEqual(self.rows('lanjing_import_batches'),1)
   with sqlite3.connect(self.db) as c:
    self.assertEqual(c.execute("SELECT excluded,status FROM customers WHERE name='Company 0002'").fetchone(),(1,'待人工审核'))
    self.assertEqual(c.execute('SELECT status FROM lanjing_import_batches').fetchone()[0],'committed')
   second=B.import_selected(['KID:CUS-0001','KID:CUS-0002'],confirmed=True,dbfile=self.db)
   self.assertEqual((second['created'],second['existing']),(0,2))
   self.assertEqual(self.rows('customers'),2)
   self.assertEqual(self.rows('lanjing_import_batches'),2)
   self.assertEqual(self.rows('email_outbox'),0)
   self.assertEqual(self.rows('sales_opportunities'),0)
 def test_second_insert_failure_rolls_back_all(self):
  with sqlite3.connect(self.db) as c:
   c.execute("CREATE TRIGGER fail_second BEFORE INSERT ON customers WHEN NEW.name='Company 0002' BEGIN SELECT RAISE(ABORT,'forced second failure'); END")
  with patch.object(B,'history',side_effect=self.facts):
   with self.assertRaises(sqlite3.IntegrityError):B.import_selected(['KID:CUS-0001','KID:CUS-0002'],confirmed=True,dbfile=self.db)
  for table in ['customers','lanjing_history_links','lanjing_knowledge_usage_log','email_outbox']:
   self.assertEqual(self.rows(table),0,table)
  with sqlite3.connect(self.db) as c:
    self.assertEqual(c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='lanjing_import_batches'").fetchone(),None)
 def test_all_targets_exceeds_manual_batch_limit_and_preserves_existing_progress(self):
  candidates=[('KID:CUS-%04d'%i,self.facts('KID:CUS-%04d'%i)) for i in range(1,26)]
  with patch.object(B,'all_target_candidates',return_value=candidates):
   with self.assertRaises(B.WorkspaceError):B.import_all_targets(dbfile=self.db)
   result=B.import_all_targets(confirmed=True,dbfile=self.db)
   self.assertEqual(result['created'],25)
   with sqlite3.connect(self.db) as c:
    c.execute("UPDATE customers SET status='已回复',first_touch_at='new-company-proof' WHERE name='Company 0001'")
   result=B.import_all_targets(confirmed=True,dbfile=self.db)
   self.assertEqual((result['created'],result['existing']),(0,25))
   with sqlite3.connect(self.db) as c:
    self.assertEqual(c.execute("SELECT status,first_touch_at FROM customers WHERE name='Company 0001'").fetchone(),('已回复','new-company-proof'))
   self.assertEqual(self.rows('email_outbox'),0)
   self.assertEqual(self.rows('sales_opportunities'),0)
 def test_unlinked_company_collision_is_not_silently_duplicated(self):
  with sqlite3.connect(self.db) as c:
   c.execute("INSERT INTO customers(id,name,norm_name,domain) VALUES('CUS-9999','Existing','existing','company0001.example')")
  with patch.object(B,'history',side_effect=self.facts):
   with self.assertRaisesRegex(B.WorkspaceError,'requires review'):
    B.import_selected(['KID:CUS-0001'],confirmed=True,dbfile=self.db)
  self.assertEqual(self.rows('customers'),1)
  self.assertEqual(self.rows('lanjing_history_links'),0)
if __name__=='__main__':unittest.main()
