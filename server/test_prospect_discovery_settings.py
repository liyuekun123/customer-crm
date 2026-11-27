import os,tempfile,unittest,json
from fastapi import HTTPException
import db
import prospect_discovery_settings as S
import prospect_discovery_run_service as RUN
import router_discovery as R
import prospect_discovery_service as PDS

class DiscoverySettingsTests(unittest.TestCase):
 def setUp(self):
  fd,self.path=tempfile.mkstemp(prefix='settings-',suffix='.db');os.close(fd);os.unlink(self.path)
  self.old=db.DB_PATH;db.DB_PATH=self.path;self.conn=db.get_conn(self.path);db.init_db(self.conn)
 def tearDown(self):
  self.conn.close();db.DB_PATH=self.old
  if os.path.exists(self.path):os.unlink(self.path)
 def test_defaults_seed_products_countries_providers_and_core(self):
  d=S.get_settings(self.conn)
  self.assertEqual(len(d['countries']),len(PDS.MVP_ACTIVE_COUNTRIES));self.assertEqual(len({x['region'] for x in d['countries']}),len(PDS.COUNTRY_REGIONS))
  self.assertEqual(d['core'],{'qualified_threshold':60,'review_threshold':45,'website_research_budget':3})
  self.assertTrue(any(x['provider_id']=='web-search' and x['fixed'] for x in d['providers']))
  self.assertTrue(any(x['provider_id']=='exhibition-public' and not x['is_enabled'] for x in d['providers']))
  self.assertTrue(any(x['provider_id']=='public-directory' and x['provider_type']=='public_directory' and not x['is_enabled'] for x in d['providers']))
  self.assertTrue(any(x['provider_id']=='importyeti-manual' and x.get('mode')=='manual' for x in d['providers']))
  self.assertTrue(any(x['provider_id']=='market-reference' and x.get('mode')=='reference' for x in d['providers']))
  self.assertEqual(d['source_registry']['version'],'source-registry-v1'); self.assertEqual(d['source_registry']['summary']['total'],0); self.assertFalse(d['source_registry']['discovery_consumes_registry'])
  self.assertGreaterEqual(len(d['products']),20); self.assertTrue(any(x.get('exact_keywords') for x in d['products']))
  self.assertTrue({'Italy','Germany','United States'}.issubset({x['country'] for x in d['countries']}))
  self.assertTrue({'Iran','Russia'}.isdisjoint({x['country'] for x in d['countries']}))
  self.conn.executemany("INSERT INTO products(code,name,category,aliases,source) VALUES(?,?,?,?,?)",[
   ('AO-1098','AO-1098','抗氧剂',None,'PRODUCT LIST-LUOKE CHEM.pdf'),
   ('HALS-783','HALS-783','受阻胺光稳定剂','HALS 783','用户确认例外'),
   ('OB-1','OB-1','荧光增白剂',None,'PRODUCT LIST-LUOKE CHEM.pdf')])
  d=S.get_settings(self.conn); codes={x['product_code'] for x in d['products']}
  self.assertTrue({'AO-1098','HALS-783','OB-1'}.issubset(codes))
  self.assertEqual(next(x for x in d['products'] if x['product_code']=='OB-1')['category'],'Optical Brightener')
 def test_save_is_idempotent_and_audited(self):
  payload={'core':{'qualified_threshold':65,'review_threshold':50,'website_research_budget':2},'products':[{'product_code':'AO-1010','is_enabled':False}],'countries':[{'country':'India','is_enabled':True,'priority':'high'}],'providers':[{'provider_id':'exhibition-public','is_enabled':True,'config':{'directory_urls':['https://expo.example/exhibitors']}}]}
  a=S.save_settings(self.conn,payload);self.assertGreaterEqual(a['changed'],4)
  b=S.save_settings(self.conn,payload);self.assertEqual(b['changed'],0)
  self.assertGreater(self.conn.execute("select count(*) from change_log where entity in ('discovery_settings','discovery_products','discovery_countries','discovery_providers')").fetchone()[0],0)
 def test_invalid_config_rejected(self):
  for payload in [
   {'core':{'qualified_threshold':10}},
   {'countries':[{'country':'India','is_enabled':True,'priority':'urgent'}]},
   {'providers':[{'provider_id':'exhibition-public','is_enabled':True,'config':{'directory_urls':['file:///tmp/x']}}]},
   {'products':[{'product_code':'NOPE','is_enabled':True}]},
  ]:
   with self.assertRaises(ValueError):S.save_settings(self.conn,payload)
 def test_source_registry_defaults_disabled_source_only_and_is_read_only_in_settings(self):
  now=db.now_str()
  self.conn.execute("""INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,country,industry_tags_json,entry_url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",('SRC-TEST-1','Test Plastics Expo','exhibition','exhibition_directory','Vietnam','[\"plastics\",\"masterbatch\"]','https://expo-source.example/exhibitors',now,now));self.conn.commit()
  row=dict(self.conn.execute("SELECT * FROM discovery_source_registry WHERE id='SRC-TEST-1'").fetchone());self.assertEqual(row['is_enabled'],0);self.assertEqual(row['source_only'],1);self.assertEqual(row['crawl_health'],'unknown')
  self.assertFalse(S.get_settings(self.conn)['source_registry']['discovery_consumes_registry'])
  model=S.get_settings(self.conn)['source_registry'];self.assertEqual(model['summary']['total'],1);self.assertEqual(model['summary']['enabled'],0);self.assertEqual(model['items'][0]['industry_tags'],['plastics','masterbatch']);self.assertFalse(model['items'][0]['is_enabled']);self.assertTrue(model['items'][0]['source_only'])
  self.conn.execute("UPDATE discovery_source_registry SET is_enabled=1 WHERE id='SRC-TEST-1'");self.conn.commit()
  self.assertTrue(S.get_settings(self.conn)['source_registry']['discovery_consumes_registry'])

 def test_disabled_product_and_country_block_new_runs(self):
  S.save_settings(self.conn,{'products':[{'product_code':'AO-1010','is_enabled':False}]})
  with self.assertRaises(ValueError):RUN.create_run(self.conn,product_codes=['AO-1010'],country='India')
  S.save_settings(self.conn,{'products':[{'product_code':'AO-1010','is_enabled':True}],'countries':[{'country':'India','is_enabled':False,'priority':'normal'}]})
  with self.assertRaises(ValueError):RUN.create_run(self.conn,product_codes=['AO-1010'],country='India')
 def test_new_run_snapshots_settings_and_old_run_survives_later_disable(self):
  S.save_settings(self.conn,{'core':{'qualified_threshold':75,'review_threshold':50,'website_research_budget':1}})
  run=RUN.create_run(self.conn,product_codes=['AO-1010'],country='India')
  saved=dict(self.conn.execute('select * from discovery_runs where id=?',(run['id'],)).fetchone()); snap=json.loads(saved['settings_snapshot_json'])
  self.assertEqual(snap['core']['qualified_threshold'],75);self.assertEqual(snap['core']['website_research_budget'],1)
  S.save_settings(self.conn,{'products':[{'product_code':'AO-1010','is_enabled':False}],'countries':[{'country':'India','is_enabled':False,'priority':'low'}],'core':{'qualified_threshold':40,'review_threshold':20,'website_research_budget':5}})
  def searcher(query,limit=12):return []
  out=RUN.execute_run_batch(self.conn,run['id'],searcher=searcher,researcher=lambda *_:{},max_queries=1)
  self.assertIn(out['status'],{'running','completed'}); self.assertEqual(json.loads(self.conn.execute('select settings_snapshot_json from discovery_runs where id=?',(run['id'],)).fetchone()[0])['core']['qualified_threshold'],75)
 def test_provider_toggle_controls_existing_provider_framework(self):
  self.assertEqual(RUN.enabled_exhibition_sources(self.conn),[])
  S.save_settings(self.conn,{'providers':[{'provider_id':'exhibition-public','is_enabled':True,'config':{'directory_urls':['https://expo.example/list']}}]})
  rows=RUN.enabled_exhibition_sources(self.conn);self.assertEqual(len(rows),1);self.assertEqual(rows[0]['config']['directory_urls'],['https://expo.example/list'])
  def test_enabled_registry_source_requires_explicit_pilot_context(self):
   now=db.now_str()
   notes=json.dumps({'ds03a_compatibility':{'status':'compatible'}})
   self.conn.execute("""INSERT INTO discovery_source_registry(
    id,source_name,source_type,provider_type,country,entry_url,access_mode,
    is_enabled,quality_tier,crawl_health,notes,source_only,created_at,updated_at
   ) VALUES(?,?,?,?,?,?,?,1,'A','healthy',?,1,?,?)""",
   ('SRC-PILOT-GATE','Pilot Association','association','association_directory','India',
    'https://pilot.example/members','static_html',notes,now,now));self.conn.commit()
   calls=[]; old=RUN.PSPILOT.collect_enabled_source_results
   def fake_collect(conn,**kwargs):
    calls.append(kwargs['source_type']);return []
   RUN.PSPILOT.collect_enabled_source_results=fake_collect
   try:
    normal=RUN.create_run(self.conn,product_codes=['AO-1010'],country='India')
    RUN.execute_run_batch(self.conn,normal['id'],searcher=lambda *_args,**_kw:[],researcher=lambda *_:{},max_queries=1)
    self.assertEqual(calls,[])
    pilot=RUN.create_run(self.conn,product_codes=['AO-1010'],country='India',strategy_context={'source_pilot':{'enabled':True,'max_queries_total':1}})
    RUN.execute_run_batch(self.conn,pilot['id'],searcher=lambda *_args,**_kw:[],researcher=lambda *_:{},max_queries=1)
    self.assertEqual(sorted(calls),['association','exhibition'])
   finally:
    RUN.PSPILOT.collect_enabled_source_results=old


 def test_run_uses_snapshotted_qualified_threshold(self):
  S.save_settings(self.conn,{'core':{'qualified_threshold':75,'review_threshold':50,'website_research_budget':1}})
  run=RUN.create_run(self.conn,product_codes=['AO-1010'],country='India')
  S.save_settings(self.conn,{'core':{'qualified_threshold':40,'review_threshold':20,'website_research_budget':5}})
  def searcher(query,limit=12):
   return [{'title':'Alpha Polymer Additives India','url':'https://alpha-settings.example/products','description':'polymer additives distributor','provider':'test'}]
  def researcher(website,products):
   return {'pages':[{'url':website,'page_type':'products','text':'India Antioxidant 1010 distributor','links':[]}],'errors':[],'company_type':'distributor','emails':['sales@alpha-settings.example'],'phones':[],'linkedin_url':None,'combined_text':'India Antioxidant 1010 distributor','matches':[{'product_code':'AO-1010','match_type':'strong','match_score':40,'reason':'exact','evidence_count':1,'evidence':[{'source_url':website}]}]}
  out=RUN.execute_run(self.conn,run['id'],searcher=searcher,researcher=researcher);self.assertEqual(out['new_candidates'],1)
  c=dict(self.conn.execute("select * from prospect_candidates where discovery_run_id=?",(run['id'],)).fetchone());self.assertEqual(c['total_score'],70);self.assertEqual(c['discovery_status'],'discovered')

 def test_router_settings_and_enabled_country_list(self):
  got=R.get_discovery_settings();self.assertEqual(len(got['countries']),len(PDS.MVP_ACTIVE_COUNTRIES))
  out=R.put_discovery_settings(R.DiscoverySettingsIn(countries=[{'country':'India','is_enabled':False,'priority':'low'}],providers=[{'provider_id':'association-public','is_enabled':True,'config':{'directory_urls':['https://assoc.example/members']}}]))
  self.assertGreaterEqual(out['changed'],2)
  enabled={x['country'] for x in R.list_discovery_countries()['items']};self.assertNotIn('India',enabled);self.assertIn('Vietnam',enabled)
 def test_ui_get_routes_never_seed_or_write_even_on_query_only_db(self):
  # A CRM reader must never compete for a write lock with background AI
  # workers. Running all three real route functions with SQLite query_only=ON
  # exposes INSERT OR IGNORE on GET even when seed rows already exist.
  from unittest.mock import patch
  import sqlite3
  before={name:self.conn.execute('SELECT COUNT(*) FROM '+name).fetchone()[0]
          for name in ('discovery_products','discovery_countries','discovery_settings')}
  def readonly():
   conn=sqlite3.connect('file:'+self.path+'?mode=ro',uri=True,timeout=1)
   conn.row_factory=sqlite3.Row
   conn.execute('PRAGMA query_only=ON')
   return conn
  with patch.object(R,'get_conn',side_effect=readonly):
   settings=R.get_discovery_settings()
   products=R.list_products()
   countries=R.list_discovery_countries()
  self.assertGreater(len(settings['countries']),0)
  self.assertGreater(len(products['items']),0)
  self.assertGreater(len(countries['items']),0)
  self.assertEqual(before,{name:self.conn.execute('SELECT COUNT(*) FROM '+name).fetchone()[0]
                           for name in before})

 def test_ui_contract(self):
  from pathlib import Path
  web=(Path(__file__).parent.parent/'web'/'app.js').read_text(); idx=(Path(__file__).parent.parent/'web'/'index.html').read_text()
  for phrase in ('Discovery Settings','loadDiscoverySettings','saveDiscoverySettings','/api/discovery/settings','只影响新 Run','Source Registry','DS-04 Pilot','每个 Source 每 Run 最多 5 个公司域名'):
   self.assertIn(phrase,web+idx)
  self.assertIn('/app.js?v=',idx)
if __name__=='__main__':unittest.main()
