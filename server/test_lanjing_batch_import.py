import unittest
from unittest.mock import patch
import lanjing_batch_import as B
from lanjing_workspace_service import WorkspaceError

FACT={'company':{'legacy_customer_id':'CUS-0001','name':'Example Polymer','domain':'example.test','country':'India','customer_type':'buyer'},'historical_only':{'excluded':False},'restrictions':[],'historical_product_mentions':['AO-168'],'evidence':[]}
class BatchTests(unittest.TestCase):
 def test_preview_readonly(self):
  with patch.object(B,'history',return_value=FACT),patch.object(B,'_open') as db:
   r=B.preview(['KID:CUS-0001']);self.assertEqual(r['count'],1);self.assertFalse(r['items'][0]['outbound_enabled']);db.assert_not_called()
 def test_requires_confirmation_and_unique_ids(self):
  with self.assertRaises(WorkspaceError):B.import_selected(['KID:CUS-0001'])
  with self.assertRaises(WorkspaceError):B.preview(['KID:CUS-0001']*2)
  with self.assertRaises(WorkspaceError):B.preview(['KID:CUS-0001']*21)
 def test_hold_preview(self):
  blocked={**FACT,'historical_only':{'excluded':True}}
  with patch.object(B,'history',return_value=blocked):
   self.assertTrue(B.preview(['KID:CUS-0001'])['items'][0]['requires_manual_review'])
 def test_fail_before_write_if_history_unavailable(self):
  with patch.object(B,'history',side_effect=RuntimeError('archive missing')),patch.object(B,'_open') as db:
   with self.assertRaises(RuntimeError):B.import_selected(['KID:CUS-0001'],confirmed=True)
   db.assert_not_called()
if __name__=='__main__':unittest.main()
