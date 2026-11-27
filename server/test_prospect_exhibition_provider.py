import unittest
import prospect_exhibition_provider as E

HTML='''<html><body><h1>Plastics Expo Exhibitors</h1><a href="https://alpha-polymers.example/products">Alpha Polymers</a><a href="https://beta-masterbatch.example/">Beta Masterbatch</a><a href="/exhibitor/internal">Internal</a></body></html>'''
class ExhibitionProviderTests(unittest.TestCase):
 def test_public_directory_contract_is_bounded_and_attributed(self):
  rows=E.discover(directory_urls=['https://expo.example/exhibitors'],country='Vietnam',product_codes=['AO-1010'],limit=1,fetcher=lambda _:HTML)
  self.assertEqual(len(rows),1); r=rows[0]; self.assertEqual(r['provider'],'exhibition_directory'); self.assertEqual(r['source_type'],'exhibition_directory'); self.assertEqual(r['source_url'],'https://expo.example/exhibitors'); self.assertEqual(r['url'],'https://alpha-polymers.example/')
 def test_fetch_failure_does_not_break_provider(self):
  self.assertEqual(E.discover(directory_urls=['https://expo.example/a'],country='India',product_codes=[],fetcher=lambda _: (_ for _ in ()).throw(OSError('blocked'))),[])
 def test_internal_profile_is_not_misrepresented_as_company_site(self):
  rows=E.discover(directory_urls=['https://expo.example/exhibitors'],country='Vietnam',product_codes=[],fetcher=lambda _:HTML)
  self.assertTrue(all('expo.example' not in x['url'] for x in rows))
if __name__=='__main__': unittest.main()

class ExhibitionIntegrationTests(unittest.TestCase):
 def setUp(self):
  import sqlite3, db
  self.conn=sqlite3.connect(':memory:'); self.conn.row_factory=sqlite3.Row
  self.conn.executescript(__import__('pathlib').Path('schema.sql').read_text())
  self.conn.execute("insert into discovery_providers(provider_id,provider_type,display_name,is_enabled,config_json) values('expo-test','exhibition_directory','Test Expo',1,?)",('{'+'"directory_urls":["https://expo.example/exhibitors"]'+'}',))
 def tearDown(self): self.conn.close()
 def test_enabled_config_and_adapter_failure_isolated(self):
  import prospect_discovery_run_service as R
  rows=R.exhibition_results(self.conn,country='Vietnam',product_codes=['AO-1010'],discoverer=lambda **kw:[{'title':'Alpha','url':'https://alpha.example/','provider':'exhibition_directory','source_type':'exhibition_directory','source_url':kw['directory_urls'][0]}])
  self.assertEqual(rows[0]['provider_id'],'expo-test'); self.assertEqual(rows[0]['source_url'],'https://expo.example/exhibitors')
  self.assertEqual(R.exhibition_results(self.conn,country='Vietnam',product_codes=[],discoverer=lambda **kw: (_ for _ in ()).throw(RuntimeError('fail'))),[])
