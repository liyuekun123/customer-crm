import unittest
import prospect_market_reference as M

class MarketReferenceTests(unittest.TestCase):
 def test_trade_map_manual_normalization(self):
  d,w=M.normalize({'country':'India','product_code':'AO-1010','source_name':'Trade Map','source_url':'https://www.trademap.org/Index.aspx','period':'2025','metric':'Import value','value':'123','unit':'USD million','hs_code':'3812'})
  self.assertEqual(d['source_kind'],'trade_map'); self.assertFalse(w); self.assertTrue(d['identity_key'])
 def test_comtrade_manual_and_public_official_source(self):
  d,w=M.normalize({'country':'Vietnam','category':'Antioxidant','source_name':'UN Comtrade','source_url':'https://comtradeplus.un.org/TradeFlow','period':'2025','metric':'imports'})
  self.assertEqual(d['source_kind'],'un_comtrade')
  d2,w2=M.normalize({'country':'Vietnam','category':'Antioxidant','source_name':'National Customs','source_url':'https://customs.example.gov/trade','period':'2025','metric':'imports'})
  self.assertEqual(d2['source_kind'],'public_official_trade')
 def test_comtrade_adapter_contract_is_bounded_and_failure_owned_by_caller(self):
  rows=M.comtrade_public_adapter(params={'reporter':'704'},limit=2,fetcher=lambda p,l:[{'a':1},{'a':2},{'a':3}]); self.assertEqual(len(rows),2)
  self.assertEqual(M.comtrade_public_adapter(params={},limit=2,fetcher=lambda p,l:{'bad':1}),[])
 def test_required_scope_and_url(self):
  with self.assertRaises(ValueError): M.normalize({'country':'India','source_url':'file:///x','product_code':'AO-1010'})
  with self.assertRaises(ValueError): M.normalize({'country':'India','source_url':'https://x.example'})
if __name__=='__main__': unittest.main()
