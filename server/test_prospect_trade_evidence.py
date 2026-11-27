import unittest
from datetime import date
import prospect_trade_evidence as T

class TradeEvidenceTests(unittest.TestCase):
 def test_importyeti_full_buyer_record_scores_trade_china_freshness(self):
  et,m,w=T.normalize_trade_payload({'evidence_type':'importyeti_trade','source_url':'https://www.importyeti.com/company/acme','relation':'buyer/importer','counterparty':'Supplier','product_description':'antioxidant 1010','shipment_date':'2026-05-01','source_country':'China'})
  self.assertEqual(et,'importyeti_trade'); self.assertFalse(w); self.assertEqual(m['relation'],'buyer_importer')
  r=T.score_trade_evidence([{'evidence_type':et,'metadata':m,'v3_record':{'purchase_evidence_eligible':True,'china_loading':True,'shipment_date':'2026-05-01'}}],today=date(2026,9,26)); self.assertEqual(r['trade_bonus'],15); self.assertEqual(r['china_source_score'],10); self.assertEqual(r['freshness_score'],5); self.assertIn('trade:buyer_product',r['signals'])
 def test_non_importyeti_trade_url_is_kept_as_public_trade_not_misrepresented(self):
  et,m,w=T.normalize_trade_payload({'evidence_type':'importyeti_trade','source_url':'https://public-trade.example/acme','relation':'buyer','product_description':'AO 168'})
  self.assertEqual(et,'manual_trade_public'); self.assertTrue(w)
 def test_supplier_only_is_lower_and_vague_link_scores_nothing(self):
  supplier=T.score_trade_evidence([{'evidence_type':'manual_trade_public','metadata':{'relation':'exporter','product_description':'additives'}}],today=date(2026,9,26)); self.assertEqual(supplier['trade_bonus'],0); self.assertEqual(supplier['china_source_score'],0)
  vague=T.score_trade_evidence([{'evidence_type':'manual_trade_public','metadata':{}}],today=date(2026,9,26)); self.assertEqual(vague['trade_bonus'],0); self.assertEqual(vague['freshness_score'],0)
if __name__=='__main__': unittest.main()
