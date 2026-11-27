import os
import tempfile
import unittest
from unittest import mock

import db
import qg07_ai_review as Q


class AutoCommercialTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=os.path.join(self.tmp.name,"lanjing.db")
        c=db.get_conn(self.path)
        db.init_db(c)
        now=db.now_str()
        c.execute(
            """INSERT INTO prospect_candidates(
              id,company_name,country,domain,website,country_validation_status,
              buyer_fit,discovery_status,contact_research_attempts,
              review_priority,created_at,updated_at)
            VALUES('PRO-AI7','Fine Polymer GmbH','Germany','polymer.example',
               'https://polymer.example','confirmed','target_buyer','discovered',
               1,80,?,?)""",(now,now),
        )
        c.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,evidence_type,
              source_url,raw_text,created_at)
            VALUES('E-AI7','PRO-AI7','website_page',
              'https://polymer.example/products',
              'We produce polymer masterbatch for plastics manufacturing.',?)""",
            (now,),
        )
        c.execute(
            """INSERT INTO prospect_contacts(
              id,candidate_id,email,source_type,source_url,role_type,
              verification_status,is_gateway,created_at,updated_at)
            VALUES('C-AI7','PRO-AI7','info@polymer.example','company_contact_page',
              'https://polymer.example/contact','general','accepted',1,?,?)""",
            (now,now),
        )
        c.commit()
        c.close()
        self.get=mock.patch.object(Q,"get_conn",side_effect=lambda:db.get_conn(self.path))
        self.status=mock.patch.object(Q.AIP,"provider_status",
            return_value={"configured":True,"mode":"codex","effective_model":"test-model"})
        self.get.start()
        self.status.start()
        self.addCleanup(self.get.stop)
        self.addCleanup(self.status.stop)
        self.calls=0

    def provider(self,conn,cid):
        self.calls+=1
        return {"decision":"relevant_buyer","confidence":0.96,
                "business_role":"polymer compounder",
                "reason":"官网展示聚合物母粒生产业务；采购具体添加剂还需确认。",
                "evidence_refs":[
                    {"source_url":"https://polymer.example/products",
                     "excerpt":"We produce polymer masterbatch for plastics manufacturing."}
                ]}

    def test_autonomous_classification_is_idempotent_and_does_not_send(self):
        first=Q.run_once(provider=self.provider)
        self.assertEqual(first["processed"],1)
        self.assertEqual(first["results"][0]["decision"],"category_worth_researching")
        later=Q.run_once(provider=self.provider)
        self.assertEqual(later["processed"],0)
        self.assertEqual(self.calls,1)
        c=db.get_conn(self.path)
        state=Q.lookup(c,"PRO-AI7")
        self.assertEqual(state["status"],"completed")
        self.assertTrue(state["evidence_refs"])
        self.assertFalse(state["authorizes_outbound"])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        c.close()

    def test_fake_unverified_quote_never_produces_relevant_auto_claim(self):
        def hallucinated(conn,cid):
            result=self.provider(conn,cid)
            result["evidence_refs"][0]["excerpt"]="This page confirms exact AO-168 purchase"
            return result
        out=Q.run_once(provider=hallucinated)
        self.assertEqual(out["results"][0]["status"],"needs_human")
        self.assertEqual(out["results"][0]["decision"],"needs_application_proof")

    def test_accepted_email_with_wrong_domain_stays_contact_research(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_contacts SET email='sales@another.example'")
        c.commit()
        c.close()
        out=Q.run_once(provider=self.provider)
        self.assertEqual(out["results"][0]["decision"],"needs_official_contact")
        self.assertEqual(out["results"][0]["status"],"completed")

    def test_bad_provider_is_cooled_and_does_not_spin(self):
        def fail(*args):
            self.calls+=1
            raise RuntimeError("provider failure")
        first=Q.run_once(provider=fail)
        again=Q.run_once(provider=fail)
        self.assertEqual(first["results"][0]["status"],"failed")
        self.assertEqual(again["processed"],0)
        self.assertEqual(self.calls,1)

    def test_paused_provider_and_held_candidate_never_call(self):
        with mock.patch.object(Q.AIP,"provider_status",
                               return_value={"configured":False}):
            out=Q.run_once(provider=self.provider)
        self.assertEqual(out["processed"],0)
        self.assertEqual(self.calls,0)
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET discovery_status='on_hold'")
        c.commit();c.close()
        out=Q.run_once(provider=self.provider)
        self.assertEqual(out["processed"],0)
        self.assertEqual(self.calls,0)

    def test_changed_source_requires_fresh_classification(self):
        Q.run_once(provider=self.provider)
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_evidence SET raw_text=raw_text||' New products.' WHERE id='E-AI7'")
        c.commit();c.close()
        out=Q.run_once(provider=self.provider)
        self.assertEqual(out["processed"],1)
        self.assertEqual(self.calls,2)

    def test_identity_tagline_is_not_sent_to_provider(self):
        c=db.get_conn(self.path)
        c.execute(
            "UPDATE prospect_candidates SET company_name=? WHERE id='PRO-AI7'",
            ("The reputable Vietnamese distributor of plastic additives since 2008",),
        )
        c.commit();c.close()
        out=Q.run_once(provider=self.provider)
        self.assertEqual(out["processed"],0)
        self.assertEqual(self.calls,0)

    def test_quota_wait_preserves_review_and_budget(self):
        result=Q.run_once(provider=lambda *a:{"provider_error":"provider_quota_wait"})
        self.assertEqual(result["action"],"provider_quota_wait")
        self.assertEqual(result["processed"],0)
        c=db.get_conn(self.path)
        self.assertEqual(Q.lookup(c,"PRO-AI7")["attempts"],0)
        self.assertEqual(Q.lookup(c,"PRO-AI7")["status"],"provider_quota_wait")
        c.close()
        result=Q.run_once(provider=self.provider)
        self.assertEqual(result["processed"],1)
        c=db.get_conn(self.path)
        self.assertEqual(Q.lookup(c,"PRO-AI7")["attempts"],1)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        c.close()


if __name__=="__main__":
    unittest.main()
