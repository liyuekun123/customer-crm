import os,tempfile,unittest,json
import db
import prospect_trade_data_decision as D


def roi(*,discovered=100,qualified=30,promoted=15,replied=1,q=.30,p=.15,reply=.10,quote=.03,primary=None,assisted=None):
    ready=discovered>=100 and qualified>=30 and promoted>=15 and replied>=1
    return {
      'status':'sufficient_data' if ready else 'insufficient_data','decision_ready':ready,
      'threshold':{
        'discovered':{'required':100,'actual':discovered,'met':discovered>=100},
        'qualified':{'required':30,'actual':qualified,'met':qualified>=30},
        'promoted':{'required':15,'actual':promoted,'met':promoted>=15},
        'real_replies':{'required':1,'actual':replied,'met':replied>=1},
      },
      'totals':{'discovered':discovered,'qualified':qualified,'promoted':promoted,'replied':replied,'rates':{'qualification_rate':q,'promotion_rate':p,'reply_rate':reply,'quote_rate':quote}},
      'primary_attribution':primary if primary is not None else [{'source_key':'web','source_label':'Web Search','discovered':100,'rates':{'qualification_rate':q,'promotion_rate':p}}],
      'assisted_attribution':assisted or [],
    }

class DecisionUnitTests(unittest.TestCase):
 def test_current_style_insufficient_data_defers(self):
  r=D.decide_from_inputs(roi(discovered=62,qualified=5,promoted=13,replied=0,q=.0806,p=.2097,reply=0,quote=0),{})
  self.assertEqual(r['status'],'defer_insufficient_data');self.assertFalse(r['decision_ready']);self.assertEqual(r['action'],'no_paid_provider_action')
 def test_reply_missing_and_qualified_missing_each_defer(self):
  self.assertEqual(D.decide_from_inputs(roi(replied=0),{})['status'],'defer_insufficient_data')
  self.assertEqual(D.decide_from_inputs(roi(qualified=29,q=.29),{})['status'],'defer_insufficient_data')
 def test_sufficient_free_sources_keep_free(self):
  r=D.decide_from_inputs(roi(q=.25,p=.12),{})
  self.assertEqual(r['status'],'keep_free_sources');self.assertTrue(r['criteria'][1]['met']);self.assertTrue(r['criteria'][2]['met'])
 def test_weak_free_sources_with_real_source_comparison_evaluates_paid(self):
  primary=[{'source_key':'web','source_label':'Web','discovered':70,'rates':{}},{'source_key':'expo','source_label':'Expo','discovered':30,'rates':{}}]
  r=D.decide_from_inputs(roi(q=.10,p=.05,primary=primary),{})
  self.assertEqual(r['status'],'evaluate_paid_trade_data');self.assertEqual(r['action'],'evaluate_only');self.assertFalse(r['provider_candidates']['enabled'])
 def test_weak_free_sources_without_comparison_keeps_free_and_requests_more_data(self):
  r=D.decide_from_inputs(roi(q=.10,p=.05),{'trade_evidence_candidates':0})
  self.assertEqual(r['status'],'keep_free_sources');self.assertTrue(any('compare >=2 free acquisition sources' in x for x in r['next_data_needed']))
 def test_trade_assisted_lift_can_trigger_evaluation_after_gate(self):
  assisted=[{'source_key':'importyeti_trade','source_label':'ImportYeti','discovered':8,'rates':{'qualification_rate':.35,'promotion_rate':.15}}]
  r=D.decide_from_inputs(roi(q=.10,p=.05,assisted=assisted),{'trade_evidence_candidates':8})
  self.assertEqual(r['status'],'evaluate_paid_trade_data');self.assertTrue(r['trade_evidence']['lift_signal'])
 def test_optional_cost_notes_are_inputs_only(self):
  r=D.decide_from_inputs(roi(),{},provider_candidates=['Volza'],monthly_cost=299,currency='USD',coverage_notes='India polymers')
  self.assertEqual(r['provider_candidates']['monthly_cost'],299);self.assertEqual(r['provider_candidates']['names'],['Volza']);self.assertFalse(r['provider_candidates']['credentials_stored']);self.assertFalse(r['safety']['auto_purchase'])

class DecisionIntegrationTests(unittest.TestCase):
 def setUp(self):
  fd,self.path=tempfile.mkstemp(prefix='trade-decision-',suffix='.db');os.close(fd);os.unlink(self.path);self.conn=db.get_conn(self.path);db.init_db(self.conn)
 def tearDown(self):self.conn.close();os.unlink(self.path)
 def test_calculate_has_no_side_effects(self):
  before={t:self.conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('prospect_candidates','customers','discovery_runs','tasks','discovery_providers')}
  r=D.calculate(self.conn,provider_candidates=['Panjiva'],monthly_cost=500,currency='USD')
  after={t:self.conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in before}
  self.assertEqual(before,after);self.assertEqual(r['status'],'defer_insufficient_data');self.assertFalse(r['provider_candidates']['enabled'])
if __name__=='__main__':unittest.main()
