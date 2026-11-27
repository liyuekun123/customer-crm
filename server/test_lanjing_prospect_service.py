import tempfile,sqlite3,unittest
from pathlib import Path
from lanjing_prospect_service import intake,list_prospects
from lanjing_workspace_service import WorkspaceError
class IsolatedProspects(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  self.db=Path(self.temp.name)/'lanjing_crm.db'
  sqlite3.connect(self.db).close()
 def test_intake_idempotent_no_contact(self):
  a=intake(name='Example Polymer',website='https://example.com',country='India',source='provider_test',dbfile=self.db)
  b=intake(name='Example Polymer',website='https://example.com',dbfile=self.db)
  self.assertEqual(a['prospect']['id'],b['prospect']['id'])
  self.assertEqual(list_prospects(dbfile=self.db)['count'],1)
  self.assertIsNone(a['prospect']['first_contact_at'])
  self.assertFalse(a['sent']);self.assertFalse(a['queued'])
 def test_reject_platform(self):
  with self.assertRaises(WorkspaceError):intake(name='Directory',website='https://alibaba.com',dbfile=self.db)
  self.assertEqual(list_prospects(dbfile=self.db)['count'],0)
if __name__=='__main__':unittest.main()

class ProspectEvaluation(unittest.TestCase):
 def test_evidence_and_score(self):
  from lanjing_prospect_service import intake,evaluate
  with tempfile.TemporaryDirectory() as folder:
   db=Path(folder)/'lanjing_crm.db';sqlite3.connect(db).close()
   p=intake(name='Polymer Works',website='https://polymerworks.example',dbfile=db)['prospect']
   r=evaluate(prospect_id=p['id'],website_text='We manufacture plastic masterbatch and polymer compounds',category=True,dbfile=db)
   self.assertEqual(r['score']['total_score'],40)
   self.assertFalse(r['sent'])
   self.assertEqual(list_prospects(dbfile=db)['prospects'][0]['status'],'researched')
