"""Synthetic DB only; no model, paid QEV, SMTP or real network."""
import tempfile,unittest,json,datetime as dt,os
from pathlib import Path
from unittest.mock import patch
import db
import customer_intake as I
import lanjing_intake_dependency_recovery as D
import lanjing_intake_trial_service as T
import lanjing_procurement_contact_research_service as P
import quickemailverification_service as Q
import procurement_schedule_policy as S

class IntakeDependencies(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"test.db")
        self.c=db.get_conn(self.path);self.addCleanup(self.c.close)
        db.init_db(self.c);Q.ensure_schema(self.c);P.ensure_schema(self.c)
        self.cid=I.submit(self.c,I.cleaned(I.Lead(company_name="Synthetic Film Polymer Ltd",website="https://synthetic-film-polymer.com",country="Turkey")),owner="usr_alex",source="manual_quick",direct=True)["customer_id"]
        self.c.execute("INSERT INTO contacts(id,customer_id,name,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES('CON-X',?,'Buyer','buyer@synthetic-film-polymer.com','Agent官网研究:https://synthetic-film-polymer.com/contact','通过',1,?,0)",(self.cid,db.now_str()))
        self.c.execute("""INSERT OR REPLACE INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,last_error,contact_id,updated_at)
            VALUES(?,'needs_human',3,'2000-01-01','copy_generation:qev_verification_pending:qev_verification_pending','CON-X',?)""",(self.cid,db.now_str()))
        import lanjing_intake_research_service as R
        R.enqueue(self.c)
        self.c.commit()
    def job(self):
        return dict(self.c.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(self.cid,)).fetchone())
    def qev(self,status,verdict=None,safe=None,accept_all=None,role=None):
        self.c.execute("""INSERT OR REPLACE INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,role_email,disposable,checked_at,valid_until,updated_at)
            VALUES('buyer@synthetic-film-polymer.com',?,?,?,?,?,0,?,?,?)""",
            (status,verdict,safe,accept_all,role,db.now_str(),"2099-01-01 00:00:00",db.now_str()))
    def test_legacy_passed_resumes_without_retries_or_send(self):
        self.qev("passed","valid",1,0,0)
        self.assertEqual(D.reconcile_qev(self.c),{"resumed":1})
        self.assertEqual(self.job()["stage"],"pending");self.assertEqual(self.job()["attempts"],3)
        self.assertEqual(D.reconcile_qev(self.c),{})
        self.assertEqual(self.c.execute("SELECT excluded FROM customers WHERE id=?",(self.cid,)).fetchone()[0],1)
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_pending_then_valid_without_increment(self):
        self.qev("queued")
        self.assertEqual(D.reconcile_qev(self.c),{"waiting":1})
        self.assertEqual(self.job()["stage"],D.WAIT)
        self.assertEqual(D.reconcile_qev(self.c),{})
        self.qev("passed","valid",1,0,0)
        self.assertEqual(D.reconcile_qev(self.c),{"resumed":1})
        self.assertEqual(self.job()["attempts"],3)
    def test_invalid_rotates_to_other_candidate(self):
        self.qev("blocked","invalid")
        self.c.execute("""INSERT INTO contacts(id,customer_id,name,email,source,verify_result,email_mx,verified_at,is_do_not_send)
             VALUES('CON-Y',?,'Another','purchase@synthetic-film-polymer.com','Agent官网研究:https://synthetic-film-polymer.com/contact','通过',1,?,0)""",(self.cid,db.now_str()))
        self.assertEqual(D.reconcile_qev(self.c),{"alternative_ready":1})
        self.assertEqual(self.job()["contact_id"],"CON-Y")
        self.assertEqual(self.c.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-X'").fetchone()[0],0)
    def test_invalid_without_alternative_queues_bounded_research(self):
        self.qev("blocked","invalid")
        self.c.execute("UPDATE crm_intake_research_jobs SET status='done',attempts=3 WHERE customer_id=?",(self.cid,))
        self.assertEqual(D.reconcile_qev(self.c),{"alternative_research":1})
        self.assertEqual(self.job()["stage"],"contact_research_pending")
        self.assertEqual(tuple(self.c.execute("SELECT status,attempts FROM crm_intake_research_jobs WHERE customer_id=?",(self.cid,)).fetchone()),("retry",3))
        self.assertEqual(D.reconcile_qev(self.c),{})
    def test_uncertain_and_true_dnc_not_released(self):
        self.qev("uncertain","valid",0,0,0)
        self.assertEqual(D.reconcile_qev(self.c),{"evidence_review":1})
        self.assertEqual(self.job()["stage"],D.REVIEW)
        self.qev("passed","valid",1,0,0)
        self.c.execute("UPDATE contacts SET is_do_not_send=1 WHERE id='CON-X'")
        self.assertEqual(D.reconcile_qev(self.c),{"contact_review":1})
        self.assertEqual(self.job()["stage"],D.REVIEW)
    def test_category_readiness_and_bounded_recrawl(self):
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',last_error='insufficient_verified_business_category',next_attempt_at='2000-01-01' WHERE customer_id=?",(self.cid,))
        self.c.execute("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id=?",(self.cid,))
        with patch.object(D,"business_evidence",return_value={"ready":False,"missing":["industry"],"reason":"intake_business_industry_missing"}):
            self.assertEqual(D.category_audit(self.c)[0]["route"],"industry_evidence_missing")
            self.assertEqual(D.reconcile_business(self.c),{"recrawl":1})
            self.assertEqual(D.reconcile_business(self.c),{})
        self.c.execute("UPDATE crm_intake_trial_jobs SET next_attempt_at='2000-01-01' WHERE customer_id=?",(self.cid,))
        with patch.object(D,"business_evidence",return_value={"ready":True,"missing":[],"reason":"intake_business_evidence_ready"}):
            self.assertEqual(D.reconcile_business(self.c),{"resumed":1})
        self.assertEqual(self.job()["stage"],"pending")
    def test_country_only_requires_exact_verified_office(self):
        self.c.execute("UPDATE customers SET country=NULL,tz=NULL WHERE id=?",(self.cid,))
        c=dict(self.c.execute("SELECT * FROM customers WHERE id=?",(self.cid,)).fetchone())
        def proof(host):
            return {"status":"verified","resolution":{"confidence":"high","domain":"synthetic-film-polymer.com","evidence":{"homepage_match":True,"website_pages_checked":1,"office_geo":{"country":"土耳其","tz":"Europe/Istanbul","source_url":"https://"+host+"/contact","evidence_kind":"verified_first_party_office_address","excerpt":"Office address: Turkey"}}}}
        self.assertFalse(D.recover_known_domain_country(self.c,c,resolver=lambda *a,**k:proof("other.com"))["ok"])
        self.assertTrue(D.recover_known_domain_country(self.c,c,resolver=lambda *a,**k:proof("synthetic-film-polymer.com"))["ok"])
        self.assertEqual(self.c.execute("SELECT country FROM customers WHERE id=?",(self.cid,)).fetchone()[0],"土耳其")
    def test_procurement_guard_skips_category_waiting(self):
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting' WHERE customer_id=?",(self.cid,))
        with patch.object(D,"enabled",return_value=True):
            self.assertIsNone(P._next_customer(self.c,db.now_str()))
        self.c.execute("UPDATE crm_intake_trial_jobs SET stage='pending' WHERE customer_id=?",(self.cid,))
        with patch.object(D,"enabled",return_value=True),patch.object(D,"business_evidence",return_value={"ready":False,"reason":"intake_business_industry_missing"}):
            self.c.commit()
            r=P._run_one(self.c,search_fn=lambda *a:self.fail("no search"),provider_fn=lambda *a:self.fail("no AI"))
            self.assertEqual(r["action"],"business_evidence_wait")
    def test_removed_budget_reservation_resumes_only_if_capacity(self):
        stamp=db.now_str()
        S.defer(self.c,self.cid,stamp,"manual_budget_reserved",S.next_day(stamp))
        b={"max_new_provider_calls":25,"new_or_uncertain_calls":20,"eligible":True}
        with patch.object(P,"_provider_research_budget",return_value=b):
            self.assertEqual(D.release_old_reservations(self.c,stamp),1)
            self.assertEqual(D.release_old_reservations(self.c,stamp),0)
        self.assertEqual(self.c.execute("SELECT next_due_at FROM crm_procurement_research WHERE customer_id=?",(self.cid,)).fetchone()[0],stamp)


class WorkerDependencyTests(unittest.TestCase):
    def setUp(self):
        from test_lanjing_intake_trial import TimeboxedFirstTouchTests
        self.fixture=TimeboxedFirstTouchTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
    def test_worker_defers_qev_without_copy_retry_even_after_expiry(self):
        f=self.fixture;f.prepare_research()
        with f.db() as c:
            c.execute("UPDATE crm_customer_intake SET created_at='2000-01-01 00:00:00' WHERE customer_id=?",(f.customer_id,))
            c.commit()
        with patch.object(T.AIP,"provider_status",return_value={"callable":True,"mode":"codex"}),patch.object(T,"_hard_errors",return_value=[]),patch.object(T.FIRST,"_facts",return_value=({},{})),patch.object(T.REFERRAL,"provider_history_pack",return_value={}),patch("lanjing_generic_recipient_review.before_new_cold_draft",return_value={"allowed":True}),patch("first_touch_business_quality.brief",return_value={}):
            r=T.run_once(check_fn=f.fake_mx,copy_fn=lambda *a,**k:(None,None,"qev_verification_pending"))
        self.assertEqual(r["action"],D.WAIT)
        with f.db() as c:
            row=c.execute("SELECT stage,attempts FROM crm_intake_trial_jobs WHERE customer_id=?",(f.customer_id,)).fetchone()
            self.assertEqual(tuple(row),(D.WAIT,0))
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
