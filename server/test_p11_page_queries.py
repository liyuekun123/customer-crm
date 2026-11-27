"""Page query contract, bounded query counts and employee privacy."""
import unittest
import test_m720_iris_shared_prospect_pipeline as FIXTURE
import multi_sales_shared_prospect_pipeline_m720 as PIPE
import multi_sales_original_api_compat as CUSTOMERS


class PageQueryTests(unittest.TestCase):
    def setUp(self):
        fx=FIXTURE.SharedProspectPipelineTests(
            "test_prospect_workbench_details_shared_but_other_customer_link_redacted")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.db=fx.db

    def test_summary_batch_and_score_missing_and_owner_redaction(self):
        self.db.execute("""INSERT INTO prospect_scores
            (candidate_id,total_score,product_score,industry_score)
            VALUES('PRO-M720-READY',73,12,9)""")
        self.db.executemany("""INSERT INTO prospect_contacts
            (id,candidate_id,role_type,verification_status,is_gateway)
            VALUES(?,'PRO-M720-READY',?,?,?)""",
            [('PC-T1','procurement','accepted',0),
             ('PC-T2','unknown','accepted',1),
             ('PC-T3','technical','discovered',0)])
        self.db.commit()
        for uid,visible,hidden in (
            ('usr_alex','PRO-M720-ALEX','PRO-M720-IRIS'),
            ('usr_fake_iris','PRO-M720-IRIS','PRO-M720-ALEX')):
            statements=[]
            self.db.set_trace_callback(statements.append)
            try:
                result=PIPE.prospects(self.db,uid,limit=3)
            finally:
                self.db.set_trace_callback(None)
            rows={x['id']:x for x in result['items']}
            self.assertLessEqual(len(statements),9)
            self.assertIsNotNone(rows[visible]['crm_customer_id'])
            self.assertIsNone(rows[hidden]['crm_customer_id'])
            self.assertTrue(rows[hidden]['promoted_customer_owned_by_other'])
            self.assertEqual(rows[visible]['v2_score'],{})
            self.assertEqual(rows['PRO-M720-READY']['v2_score'],
                             {'total_score':73,'product_score':12,'industry_score':9})
            self.assertEqual(rows['PRO-M720-READY']['contact_summary'],
                             {'total':3,'accepted':2,'gateway':1,
                              'accepted_gateway':1,'accepted_relevant':1})
            self.assertEqual(rows[visible]['contact_summary'],
                             {'total':0,'accepted':0,'gateway':0,
                              'accepted_gateway':0,'accepted_relevant':0})
            self.assertNotIn('contacts',rows['PRO-M720-READY'])

    def test_api_pages_stable_and_total_unchanged(self):
        for endpoint in ('/api/customers','/api/prospects'):
            for uid in ('usr_alex','usr_fake_iris'):
                result=[]
                for suffix in ('?limit=1','?limit=1&offset=1','?limit=2',
                               '?limit=2&offset=9999999999999999999999'):
                    response=self.fx.fake.get(endpoint+suffix,uid=uid)
                    self.assertEqual(response.status_code,200,response.text[:300])
                    result.append(response.json())
                a,b,whole,empty=result
                self.assertEqual(a['items']+b['items'],whole['items'])
                self.assertEqual(a['total'],whole['total'])
                self.assertEqual(empty['total'],whole['total'])
                self.assertEqual(empty['items'],[])

    def test_customer_count_predicates_preserved_for_both_employees(self):
        from multi_sales_private_channels import event_row,reply_event
        for uid in ('usr_alex','usr_fake_iris'):
            result=CUSTOMERS.customers(self.db,uid,limit=500)
            for row in result['items']:
                for key,predfn in (('n_events',event_row),('n_inbound_real',reply_event)):
                    pred,args=predfn(self.db,uid,'e')
                    expected=self.db.execute(
                        "SELECT count(*) FROM events e WHERE e.customer_id=? AND "+pred,
                        (row['id'],*args)).fetchone()[0]
                    self.assertEqual(row[key],expected)
