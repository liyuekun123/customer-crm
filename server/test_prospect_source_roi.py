import os,tempfile,unittest,json
import db, prospect_source_roi as R

class SourceRoiTests(unittest.TestCase):
 def setUp(self):
  fd,self.path=tempfile.mkstemp();os.close(fd);os.unlink(self.path);self.conn=db.get_conn(self.path);db.init_db(self.conn);self.now='2026-09-20 10:00:00'
 def tearDown(self):self.conn.close();os.unlink(self.path)
 def cand(self,cid,score=70,status='qualified',crm=None,country='India',product='AO-1010'):
  self.conn.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name,country,target_country,discovery_status,total_score,crm_customer_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",(cid,cid,cid.lower(),country,country,status,score,crm,self.now,self.now))
  self.conn.execute("INSERT INTO prospect_product_matches(id,candidate_id,product_code,match_type,match_score,reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",('M'+cid,cid,product,'strong',40,'x',self.now,self.now))
 def ev(self,eid,cid,etype,raw=None):
  self.conn.execute("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,confidence,created_at) VALUES(?,?,?,?,?,?,?)",(eid,cid,etype,'https://source.example',raw or '',.7,self.now))
 def customer(self,cid,status='待背调'):
  self.conn.execute("INSERT INTO customers(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",(cid,cid,status,self.now,self.now))
 def test_primary_and_assisted_attribution_multi_source(self):
  self.cand('P1'); self.ev('E1','P1','web_search_result',json.dumps({'provider':'bing_html'})); self.ev('E2','P1','importyeti_trade')
  self.conn.execute("UPDATE prospect_candidates SET domain='p1.example' WHERE id='P1'")
  self.conn.execute("UPDATE prospect_evidence SET raw_text=?,metadata_json=? WHERE id='E2'",("P1 imports AO-1010",json.dumps({"access_basis":"public_original","access_authorized":True,"record_ref":"SYN-1","buyer_name":"P1","buyer_domain":"p1.example","relation":"buyer","direction":"import","product_description":"AO-1010","shipment_date":"2026-09-01","loading_port":"Qingdao"})))
  a=R.candidate_sources(self.conn,'P1');self.assertEqual(a['primary']['source_key'],'bing_html');self.assertEqual({x['source_key'] for x in a['assisted']},{'bing_html','importyeti_trade'})
  out=R.calculate(self.conn);self.assertEqual(out['primary_attribution'][0]['discovered'],1);self.assertEqual(sum(x['discovered'] for x in out['assisted_attribution']),2)
  row=out['primary_attribution'][0];self.assertEqual(row['maturity']['stage'],'insufficient_data');self.assertFalse(row['maturity']['allocation_allowed']);self.assertFalse(row['maturity']['winner_selection_allowed'])
  self.assertTrue(out['safety']['read_only']);self.assertTrue(out['safety']['statistics_only']);self.assertFalse(out['safety']['source_allocation_enabled']);self.assertFalse(out['safety']['auto_source_enable_disable'])
 def test_public_and_trade_directory_source_ids_are_attributed(self):
  self.cand('PUB');self.ev('EP','PUB','public_directory',json.dumps({'source_id':'SRC-PUB','source_name':'Public Source'}))
  self.cand('TRD');self.ev('ET','TRD','trade_council_directory',json.dumps({'source_id':'SRC-TRD','source_name':'Trade Source'}))
  self.conn.commit()
  r=R.calculate(self.conn)
  keys={x['source_key'] for x in r['primary_attribution']}
  self.assertIn('SRC-PUB',keys);self.assertIn('SRC-TRD',keys)
 def test_real_outcomes_and_drafts_bounce_not_reply(self):
  self.customer('C1');self.cand('P1',crm='C1',status='promoted_to_crm');self.ev('E1','P1','association_directory',json.dumps({'provider_id':'assoc-a'}))
  self.conn.execute("INSERT INTO email_outbox(id,customer_id,status,approval_status,created_at,updated_at) VALUES('O1','C1','awaiting_approval','pending',?,?)",(self.now,self.now))
  self.conn.execute("INSERT INTO email_bounces(id,imap_folder,imap_uidvalidity,imap_uid,recipient,customer_id,match_status,created_at,updated_at) VALUES('B1','INBOX','1','1','x@x.com','C1','applied',?,?)",(self.now,self.now))
  r=R.calculate(self.conn);self.assertEqual(r['totals']['contacted'],0);self.assertEqual(r['totals']['replied'],0)
  self.conn.execute("UPDATE email_outbox SET status='sent',sent_at=? WHERE id='O1'",(self.now,));self.conn.execute("INSERT INTO email_inbound(id,imap_folder,imap_uidvalidity,imap_uid,kind,match_status,customer_id,created_at,updated_at) VALUES('I1','INBOX','1','2','reply','applied','C1',?,?)",(self.now,self.now));self.conn.execute("INSERT INTO quotes(id,customer_id,product_code,price,currency,created_at) VALUES('Q1','C1','AO-1010',2.8,'USD',?)",(self.now,));self.conn.commit()
  r=R.calculate(self.conn);self.assertEqual(r['totals']['contacted'],1);self.assertEqual(r['totals']['replied'],1);self.assertEqual(r['totals']['quoted'],1);self.assertEqual(r['totals']['won'],0)
 def test_filters_and_market_reference_excluded(self):
  self.cand('P1',country='India');self.ev('E1','P1','exhibition_directory',json.dumps({'provider_id':'expo-a'}))
  self.cand('P2',country='Vietnam',product='UV-531');self.ev('E2','P2','web_search_result',json.dumps({'provider':'duckduckgo_html'}));self.conn.commit()
  self.assertEqual(R.calculate(self.conn,country='India')['totals']['discovered'],1);self.assertEqual(R.calculate(self.conn,product_code='UV-531')['totals']['discovered'],1);self.assertEqual(R.calculate(self.conn,provider='expo-a')['totals']['discovered'],1); self.assertEqual(R.calculate(self.conn,source='duckduckgo_html')['totals']['discovered'],1); self.assertEqual(R.calculate(self.conn,date_from='2026-09-01',date_to='2026-09-30')['totals']['discovered'],2)
  self.assertTrue(all(x['source_key']!='trade_map' for x in R.calculate(self.conn)['assisted_attribution']))
 def test_qualified_excludes_invalid_buyer_candidates(self):
  self.cand('VALID',score=70,status='qualified')
  self.cand('REJECTED',score=80,status='rejected')
  self.cand('HELD',score=80,status='on_hold')
  self.cand('PEER',score=80,status='qualified')
  self.cand('MISMATCH',score=80,status='qualified')
  self.conn.execute("UPDATE prospect_candidates SET buyer_fit='supplier_peer' WHERE id='PEER'")
  self.conn.execute("UPDATE prospect_candidates SET country_validation_status='mismatch' WHERE id='MISMATCH'")
  self.conn.commit()
  r=R.calculate(self.conn)
  self.assertEqual(r['totals']['qualified'],1)

 def test_qualified_uses_run_snapshot_threshold(self):
  self.conn.execute("INSERT INTO discovery_runs(id,product_scope,country_scope,status,settings_snapshot_json) VALUES('R50','[]','[]','completed',?)",(json.dumps({'core':{'qualified_threshold':50}}),))
  self.conn.execute("INSERT INTO discovery_runs(id,product_scope,country_scope,status,settings_snapshot_json) VALUES('R65','[]','[]','completed',?)",(json.dumps({'core':{'qualified_threshold':65}}),))
  self.cand('P50',score=55,status='qualified')
  self.cand('P65',score=60,status='qualified')
  self.conn.execute("UPDATE prospect_candidates SET discovery_run_id='R50' WHERE id='P50'")
  self.conn.execute("UPDATE prospect_candidates SET discovery_run_id='R65' WHERE id='P65'")
  self.conn.commit()
  r=R.calculate(self.conn)
  self.assertEqual(r['totals']['qualified'],1)
  self.assertIn('snapshotted qualified_threshold',r['definitions']['qualified'])

 def test_v2_reviewed_qualified_is_separate_from_discovery_gate(self):
  for i in range(30):
   cid='V'+str(i); self.cand(cid,score=25,status='promoted_to_crm',crm=None)
   self.conn.execute("UPDATE prospect_candidates SET buyer_fit='target_buyer',country_validation_status='confirmed' WHERE id=?",(cid,))
   self.conn.execute("INSERT INTO prospect_scores(candidate_id,trade_score,product_score,industry_score,contact_score,china_source_score,freshness_score,total_score,grade,score_reason_json,score_signals_json,calculated_at,score_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(cid,10,15,15,10,0,0,50,'C','[]','[]',self.now,'v2.1'))
  self.conn.commit()
  r=R.calculate(self.conn)
  self.assertEqual(r['totals']['qualified'],0)
  self.assertEqual(r['v2_validation']['threshold']['reviewed_qualified']['actual'],30)
  self.assertTrue(r['v2_validation']['threshold']['reviewed_qualified']['met'])
  self.assertFalse(r['decision_ready'])
  self.assertTrue(r['v2_validation']['informational_only'])
  self.assertIn('does not replace Discovery qualified',r['definitions']['v2_reviewed_qualified'])

 def test_source_maturity_early_comparison_and_mature(self):
  early=R._source_maturity({'discovered':10,'qualified':1,'promoted':0,'replied':0})
  self.assertEqual(early['stage'],'early_comparison');self.assertTrue(early['early_comparison']['met']);self.assertFalse(early['mature']);self.assertFalse(early['allocation_allowed'])
  mature=R._source_maturity({'discovered':100,'qualified':30,'promoted':15,'replied':1})
  self.assertEqual(mature['stage'],'mature_roi');self.assertTrue(mature['mature']);self.assertFalse(mature['winner_selection_allowed'])

 def test_threshold_insufficient_and_sufficient(self):
  for i in range(100):
   crm='C'+str(i) if i<15 else None
   if crm:self.customer(crm)
   self.cand('P'+str(i),score=70 if i<30 else 50,status='promoted_to_crm' if crm else 'qualified' if i<30 else 'discovered',crm=crm);self.ev('E'+str(i),'P'+str(i),'web_search_result',json.dumps({'provider':'bing_html'}))
  self.conn.commit();r=R.calculate(self.conn);self.assertEqual(r['status'],'insufficient_data');self.assertFalse(r['threshold']['real_replies']['met']);self.assertLessEqual(r['totals']['rates']['promotion_rate'],1.0);self.assertEqual(r['totals']['denominators']['promotion'],'discovered')
  self.conn.execute("INSERT INTO email_outbox(id,customer_id,status,approval_status,created_at,updated_at) VALUES('O','C0','sent','approved',?,?)",(self.now,self.now));self.conn.execute("INSERT INTO email_inbound(id,imap_folder,imap_uidvalidity,imap_uid,kind,match_status,customer_id,created_at,updated_at) VALUES('I','INBOX','1','1','reply','applied','C0',?,?)",(self.now,self.now));self.conn.commit();r=R.calculate(self.conn);self.assertEqual(r['status'],'sufficient_data');self.assertTrue(r['decision_ready']);self.assertEqual(r['primary_attribution'][0]['maturity']['stage'],'mature_roi');self.assertEqual(r['roi_maturity']['mature_source_count'],1);self.assertFalse(r['roi_maturity']['allocation_enabled'])

 def test_batch_preloading_events_fallback_won_and_chunking(self):
  self.customer('CWON', status='已成交')
  self.customer('CEVT', status='跟进中')
  self.cand('PWON', score=70, status='promoted_to_crm', crm='CWON')
  self.cand('PEVT', score=70, status='promoted_to_crm', crm='CEVT')
  self.ev('EWON', 'PWON', 'web_search_result', json.dumps({'provider': 'bing_html'}))
  self.ev('EEVT', 'PEVT', 'web_search_result', json.dumps({'provider': 'bing_html'}))
  self.conn.execute("INSERT INTO events(id,customer_id,channel,event_type,direction,body,intent,created_at) VALUES('EV1','CEVT','email','跟进邮件','out','sent manually','',?)", (self.now,))
  self.conn.execute("INSERT INTO events(id,customer_id,channel,event_type,direction,body,intent,created_at) VALUES('EV2','CEVT','email','客户回复','in','interested','意向询问',?)", (self.now,))
  self.conn.execute("INSERT INTO events(id,customer_id,channel,event_type,direction,body,intent,created_at) VALUES('EV3','CWON','email','客户回复','in','ooo','自动回复',?)", (self.now,))
  for i in range(450):
   cid = f'CB-{i}'
   self.cand(cid, score=65 if i % 2 == 0 else 50, status='qualified' if i % 2 == 0 else 'discovered')
   self.ev(f'EB-{i}', cid, 'web_search_result', json.dumps({'provider': 'duckduckgo_html'}))
  self.conn.commit()
  r = R.calculate(self.conn)
  self.assertEqual(r['totals']['discovered'], 452)
  self.assertEqual(r['totals']['won'], 1)
  self.assertEqual(r['totals']['contacted'], 1)
  self.assertEqual(r['totals']['replied'], 1)
  r_india = R.calculate(self.conn, country='India')
  self.assertEqual(r_india['totals']['discovered'], 452)
if __name__=='__main__': unittest.main()
