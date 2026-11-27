import os,tempfile,unittest
import db, prospect_score_service as S
class ScoreTests(unittest.TestCase):
 def setUp(self):
  fd,self.path=tempfile.mkstemp();os.close(fd);os.unlink(self.path);self.conn=db.get_conn(self.path);db.init_db(self.conn);now=db.now_str();self.conn.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name,buyer_fit,country_validation_status,created_at,updated_at) VALUES('P','X','x','target_buyer','confirmed',?,?)",(now,now));self.conn.execute("INSERT INTO prospect_product_matches(id,candidate_id,product_code,match_type,match_score,reason,created_at,updated_at) VALUES('M','P','AO-1010','strong',40,'exact',?,?)",(now,now));self.conn.commit()
 def tearDown(self):self.conn.close();os.unlink(self.path)
 def contact(self,cid,role,status='accepted',email='a@x.com'):
  n=db.now_str();self.conn.execute("INSERT INTO prospect_contacts(id,candidate_id,role_type,email,confidence,verification_status,created_at,updated_at) VALUES(?,?,?,?,.9,?,?,?)",(cid,'P',role,email,status,n,n))
 def test_no_contact_and_role_difference_and_persistence(self):
  a=S.recalculate(self.conn,'P');self.assertEqual(a['contact_score'],0);self.assertEqual(a['total_score'],60)
  self.contact('C1','sales_referral');b=S.recalculate(self.conn,'P');self.assertGreater(b['contact_score'],0)
  self.conn.execute("DELETE FROM prospect_contacts");self.contact('C2','procurement');c=S.recalculate(self.conn,'P');self.assertGreater(c['contact_score'],b['contact_score']);self.assertEqual(S.get_score(self.conn,'P')['total_score'],c['total_score']);self.assertEqual(S.recalculate(self.conn,'P')['total_score'],c['total_score'])
 def test_unaccepted_contact_scores_zero(self):
  self.contact('C1','procurement','likely');self.assertEqual(S.recalculate(self.conn,'P')['contact_score'],0)
 def test_hard_risk_caps(self):
  self.contact('C1','procurement');self.conn.execute("UPDATE prospect_candidates SET buyer_fit='supplier_peer' WHERE id='P'");self.assertLessEqual(S.recalculate(self.conn,'P')['total_score'],39)
  self.conn.execute("UPDATE prospect_candidates SET buyer_fit='target_buyer',country_validation_status='mismatch' WHERE id='P'");self.assertLessEqual(S.recalculate(self.conn,'P')['total_score'],29)
if __name__=='__main__':unittest.main()
