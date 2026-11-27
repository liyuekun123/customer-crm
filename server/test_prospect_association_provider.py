import unittest, sqlite3
from pathlib import Path
import prospect_association_provider as A
import prospect_discovery_run_service as R
HTML='''<html><body><h1>Member Directory</h1><a href="https://alpha-polymer.example/products">Alpha Polymer</a><a href="https://beta-compound.example/">Beta Compound</a><a href="/members/internal">Internal</a></body></html>'''
class AssociationProviderTests(unittest.TestCase):
 def test_contract_bounded_attributed_and_internal_skipped(self):
  rows=A.discover(directory_urls=['https://association.example/members'],country='India',product_codes=['AO-1010'],limit=1,fetcher=lambda _:HTML)
  self.assertEqual(len(rows),1); self.assertEqual(rows[0]['source_type'],'association_directory'); self.assertEqual(rows[0]['source_url'],'https://association.example/members'); self.assertNotIn('association.example',rows[0]['url'])
 def test_failure_isolated(self):
  self.assertEqual(A.discover(directory_urls=['https://association.example/members'],country='India',product_codes=[],fetcher=lambda _: (_ for _ in ()).throw(OSError('blocked'))),[])
 def test_config_adapter_is_independent(self):
  c=sqlite3.connect(':memory:');c.row_factory=sqlite3.Row;c.executescript(Path('schema.sql').read_text());c.execute("insert into discovery_providers(provider_id,provider_type,display_name,is_enabled,config_json) values('assoc-test','association_directory','Assoc',1,?)",('{"directory_urls":["https://association.example/members"]}',))
  rows=R.association_results(c,country='India',product_codes=['AO-1010'],discoverer=lambda **kw:[{'title':'A','url':'https://a.example/','provider':'association_directory','source_type':'association_directory','source_url':kw['directory_urls'][0]}]);self.assertEqual(rows[0]['provider_id'],'assoc-test');c.close()
if __name__=='__main__':unittest.main()
