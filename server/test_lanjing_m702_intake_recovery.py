"""M7-02: fictional intake input correction and opt-out safety only."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import customer_intake as INTAKE
import crm_contact_research_service as CONTACT
import lanjing_intake_research_service as RESEARCH
import lanjing_intake_trial_service as TRIAL
import services as SV


class CorrectedIntakeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m702_fake_intake_")
        self.path=str(Path(self.tmp.name)/"fake.sqlite")
        with self.conn() as c:
            db.init_db(c)
            item=INTAKE.submit(c,INTAKE.cleaned(INTAKE.Lead(
                company_name="Synthetic Corrected Masterbatch Ltd",
                country="Turkey",
            )),owner="usr_alex",source="manual_quick",direct=True)
            self.cid=item["customer_id"]
            c.commit()
        self.test_db=patch.object(RESEARCH,"get_conn",lambda:db.get_conn(self.path))
        self.company=patch.object(RESEARCH.SCOPE,"active_company",
                                  return_value="LANJING")
        self.test_db.start()
        self.company.start()

    def tearDown(self):
        self.company.stop()
        self.test_db.stop()
        self.tmp.cleanup()

    def conn(self):
        return db.get_conn(self.path)

    def hold_job(self, reason, attempts=3):
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human', attempts=?, last_error=?,
                updated_at='2026-01-01 09:00:00'
                WHERE customer_id=?""",(attempts,reason,self.cid))
            c.commit()

    def test_no_new_evidence_never_reopens_exhausted_lookup(self):
        self.hold_job("official_company_domain_unverified")
        with self.conn() as c:
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_new_website_candidate_reopens_once_without_resetting_attempts(self):
        self.hold_job("official_company_domain_unverified")
        with self.conn() as c:
            c.execute("UPDATE customers SET domain=? WHERE id=?",
                      ("synthetic-corrected.example.com",self.cid))
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[self.cid])
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            r=c.execute("SELECT status,attempts,last_error FROM crm_intake_research_jobs").fetchone()
            self.assertEqual(tuple(r),("retry",3,"new_intake_input_retry"))
            self.assertEqual(c.execute("""SELECT count(*) FROM change_log
                WHERE field='corrected_intake_inputs_recovery'""").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (self.cid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            c.commit()

        def official_pages(site, products):
            self.assertEqual(site,"synthetic-corrected.example.com")
            return {
                "website":"https://synthetic-corrected.example.com",
                "pages":[{"url":"https://synthetic-corrected.example.com/contact",
                          "text":"Synthetic Corrected Masterbatch Ltd makes film masterbatch"}],
                "contacts":[],"matches":[],"company_type":"masterbatch",
                "application_keywords":["film"],"errors":[],
                "contact_research_status":"no_contact_found"
            }
        r=RESEARCH.run_once(research_fn=official_pages)
        self.assertEqual(r["action"],"researched")
        with self.conn() as c:
            self.assertEqual(c.execute("SELECT attempts FROM crm_intake_research_jobs"
                                       ).fetchone()[0],4)
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (self.cid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_corrected_country_requires_audited_material_change(self):
        with self.conn() as c:
            c.execute("UPDATE customers SET country=NULL WHERE id=?",(self.cid,))
            c.commit()
        self.hold_job("company_name_or_country_insufficient",1)
        with self.conn() as c:
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            c.execute("UPDATE customers SET country='Turkey' WHERE id=?",(self.cid,))
            SV.log_change(c,"customers",self.cid,"country",None,"Turkey",
                          actor="fictional_test_owner",reason="valid country supplied")
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[self.cid])
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            self.assertEqual(c.execute("SELECT attempts FROM crm_intake_research_jobs"
                                       ).fetchone()[0],1)

    def test_employee_owner_is_preserved_when_research_requeues(self):
        self.hold_job("official_company_domain_unverified")
        with self.conn() as c:
            c.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
                VALUES('usr_synthetic_iris','synthetic-iris@example.test',
                       'Synthetic Employee','sales','active')""")
            c.execute("UPDATE customers SET owner_user_id=?,domain=? WHERE id=?",
                      ("usr_synthetic_iris","synthetic-corrected.example.com",self.cid))
            c.execute("UPDATE crm_customer_intake SET owner_user_id=? WHERE customer_id=?",
                      ("usr_synthetic_iris",self.cid))
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[self.cid])
            owner=c.execute("SELECT owner_user_id FROM customers WHERE id=?",
                            (self.cid,)).fetchone()[0]
            self.assertEqual(owner,"usr_synthetic_iris")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_different_hold_never_gets_reopened(self):
        self.hold_job("official_company_domain_unverified")
        with self.conn() as c:
            c.execute("UPDATE customers SET domain=?,exclude_reason=? WHERE id=?",
                      ("synthetic-corrected.example.com","explicit do not contact",
                       self.cid))
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])

    def test_missing_country_enters_bounded_research_without_outreach(self):
        with self.conn() as c:
            c.execute("UPDATE customers SET country=NULL WHERE id=?",(self.cid,))
            c.commit()
        r=RESEARCH.run_once()
        self.assertEqual(r["action"],"retry")
        self.assertEqual(r["reason"],"official_company_domain_unverified")
        with self.conn() as c:
            job=c.execute("SELECT status,attempts FROM crm_intake_research_jobs").fetchone()
            self.assertEqual(tuple(job),("retry",1))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_optout_contact_and_customer_notes_do_not_crash_or_sneak_through(self):
        with self.conn() as c:
            c.execute("UPDATE customers SET domain=?,notes=? WHERE id=?",
                      ("synthetic-corrected.example.com",
                       "Customer explicitly said do not contact",self.cid))
            c.execute("""INSERT INTO contacts
                (id,customer_id,email,source,notes,is_do_not_send,verify_note,
                 verify_result,email_mx)
                VALUES(?,?,?,?,?,0,'', '通过',1)""",(
                "CNT-SYN",self.cid,"info@synthetic-corrected.example.com",
                CONTACT.SOURCE_PREFIX+":https://synthetic-corrected.example.com/contact",
                "Customer said not interested"))
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                    (self.cid,)).fetchone())
            self.assertIsNone(TRIAL._candidate(c,customer))
            with patch.object(TRIAL.FIRST,"_restriction_errors",return_value=[]),\
                 patch.object(TRIAL.FIRST,"_has_touch",return_value=False),\
                 patch.object(TRIAL.FIRST,"_has_customer_inbound",return_value=False),\
                 patch.object(TRIAL.FIRST,"_active_draft",return_value=False),\
                 patch.object(TRIAL.FIRST,"_pending_whatsapp",return_value=False):
                blockers=TRIAL._hard_errors(c,customer,None,{})
            self.assertIn("explicit_opt_out_in_notes",blockers)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
