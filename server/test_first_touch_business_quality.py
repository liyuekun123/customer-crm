"""Isolated tests for first-touch business-unit attribution and copy relevance."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import first_touch_business_quality as B
import lanjing_grade_redraft_recovery as REDRAFT
import email_outbox_service as EOS


class BusinessScopeQualityTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.c.execute("""INSERT INTO customers
            (id,name,domain,country,source_primary,status,excluded,owner_user_id,notes)
            VALUES('CUS-SCOPE','Atlas Holdings - Woven Packaging',
                   'atlas.example','Kenya','Customer Intake',
                   '待开发',0,'usr_alex','PP woven sacks and packaging')""")
        self.c.execute("""INSERT INTO crm_customer_intake
            (id,owner_user_id,source,request_key,status,customer_id,created_at,updated_at)
            VALUES('INT-SCOPE','usr_alex','external','scope-test','created_hold',
                   'CUS-SCOPE','2026-11-10','2026-11-10')""")
        self.c.execute("""INSERT INTO contacts
            (id,customer_id,email,source,verify_result,email_mx,verified_at)
            VALUES('CON-SCOPE','CUS-SCOPE','info@atlas.example',
                   'Agent官网研究:https://atlas.example/contact','通过',1,'2026-11-10')""")
        self.c.execute("""INSERT INTO tasks
            (id,customer_id,task_type,status)
            VALUES('TSK-SCOPE','CUS-SCOPE','first_touch','open')""")
        self.c.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,task_id,to_addr,subject,body_text,
            status,approval_status,ai_provider,ai_prompt_version,ai_metadata_json,
            sales_owner_user_id,mailbox_account_id,created_at,updated_at)
            VALUES('EML-SCOPE','CUS-SCOPE','CON-SCOPE','TSK-SCOPE',
              'info@atlas.example','Antioxidants for masterbatch',
              'Your masterbatch offering is interesting. We offer antioxidants. Could you forward this to procurement?',
              'awaiting_approval','awaiting_approval','codex',
              'lanjing-intake-timeboxed-first-touch-v1',?,
              'usr_alex','mail_alex_lanjing','2026-11-10','2026-11-10')""",
            (json.dumps({"trial_inquiry_only":True}),))
        self.c.execute("""INSERT INTO crm_intake_trial_jobs
            (customer_id,stage,contact_id,outbox_id,next_attempt_at,updated_at)
            VALUES('CUS-SCOPE','awaiting_approval','CON-SCOPE',
                   'EML-SCOPE','2026-11-10','2026-11-10')""")
        self.c.commit()

    def tearDown(self):
        self.c.close()

    def test_parent_group_masterbatch_is_not_assumed_for_woven_unit(self):
        s=B.brief(self.c,dict(self.c.execute(
            "SELECT * FROM customers WHERE id='CUS-SCOPE'").fetchone()))
        self.assertEqual(s["target_unit"],"Woven Packaging")
        old=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-SCOPE'").fetchone())
        errors=B.quality_errors(old["subject"],old["body_text"],s)
        self.assertIn("business_scope_other_group_unit_masterbatch_claim_review",errors)
        self.assertNotIn("business_scope_missing_named_target_unit",errors)

    def test_precise_but_conditional_unit_supplier_intro_passes(self):
        s=B.brief(self.c,dict(self.c.execute(
            "SELECT * FROM customers WHERE id='CUS-SCOPE'").fetchone()))
        good=("Antioxidant and HALS supply for Woven Packaging",
              "For applications such as woven sacks and polypropylene woven "
              "packaging, antioxidants can support processing stability, "
              "and HALS light stabilizers may help outdoor durability where "
              "relevant. Could you forward this to the Woven Packaging purchasing team?")
        self.assertEqual(B.quality_errors(*good,s),[])

    def test_specific_container_application_required_not_generic_catalogue(self):
        self.c.execute("""UPDATE customers SET
            name='Synthetic Household Plastics',notes='Buckets and plastic chairs'
            WHERE id='CUS-SCOPE'""")
        s=B.brief(self.c,dict(self.c.execute(
            "SELECT * FROM customers WHERE id='CUS-SCOPE'").fetchone()))
        self.assertIn("business_scope_application_specificity_suggestion",
                      B.quality_errors("Polymer additives","We offer "
                      "antioxidants and UV absorbers. Could you forward this "
                      "to purchasing?",s))
        good=("Antioxidants and HALS for household plastic applications",
              "For applications such as moulded containers and outdoor plastic "
              "chairs, antioxidants can help processing stability and HALS "
              "may support weathering performance if relevant. "
              "Could you forward this to your raw-material procurement colleague?")
        self.assertEqual(B.quality_errors(*good,s),[])

    def test_versioned_review_gate_blocks_bad_new_draft_but_not_old_policy(self):
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            row=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-SCOPE'").fetchone())
            self.assertEqual(B.draft_errors(self.c,row),[])
            meta=json.loads(row["ai_metadata_json"])
            meta["business_copy_quality_version"]=B.VERSION
            row["ai_metadata_json"]=json.dumps(meta)
            self.assertEqual(B.draft_errors(self.c,row),[])
            self.assertTrue(B.draft_advisories(self.c,row))
            self.assertEqual(EOS.mandatory_ai_source_errors(row,self.c),[])

    def test_cancelled_restored_review_lineage_recovery_is_scoped(self):
        self.c.execute("""UPDATE email_outbox SET status='cancelled',
            approval_status='revoked' WHERE id='EML-SCOPE'""")
        self.c.execute("""INSERT INTO email_outbox(
          id,customer_id,contact_id,task_id,to_addr,subject,body_text,
          status,approval_status,ai_provider,ai_prompt_version,ai_metadata_json,
          sales_owner_user_id,mailbox_account_id,created_at,updated_at)
          SELECT 'EML-SCOPE-NEW',customer_id,contact_id,task_id,to_addr,
             subject,body_text,'awaiting_approval','awaiting_approval',ai_provider,
             ai_prompt_version,? ,sales_owner_user_id,mailbox_account_id,
             created_at,updated_at
          FROM email_outbox WHERE id='EML-SCOPE'""",
          (json.dumps({"trial_inquiry_only":True,
                       "supersedes_email_id":"EML-SCOPE",
                       "restored_personal_cancelled_schedule":True}),))
        self.c.commit()
        with (patch.dict(REDRAFT.REQUESTED_SOURCES,
                         {"EML-SCOPE-NEW":"CUS-SCOPE"},clear=True),
              patch.object(REDRAFT.IDENTITY,"ai_sender_context",
                 return_value={"user_id":"usr_alex",
                               "mailbox_account_id":"mail_alex_lanjing"})):
            self.assertTrue(REDRAFT.eligible(self.c,"EML-SCOPE-NEW"))
            result=REDRAFT.reconcile(self.c)
            self.assertEqual(result["requeued"],["EML-SCOPE-NEW"])
            self.c.commit()
            self.assertTrue(REDRAFT.eligible(self.c,"EML-SCOPE-NEW",requeued=True))
            self.assertEqual(self.c.execute(
                "SELECT status FROM email_outbox WHERE id='EML-SCOPE-NEW'").fetchone()[0],
                "awaiting_approval")

    def test_materially_new_prompt_can_retry_once_but_not_clear_hard_gates(self):
        with (patch.dict(REDRAFT.REQUESTED_SOURCES,
                         {"EML-SCOPE":"CUS-SCOPE"},clear=True),
              patch.object(REDRAFT.IDENTITY,"ai_sender_context",
                 return_value={"user_id":"usr_alex",
                               "mailbox_account_id":"mail_alex_lanjing"})):
            self.assertEqual(REDRAFT.reconcile(self.c)["requeued"],["EML-SCOPE"])
            self.c.commit()
            self.c.execute("""UPDATE crm_intake_trial_jobs SET
              stage='needs_human',last_error=?
              WHERE customer_id='CUS-SCOPE'""",
              ("copy_generation:provider_copy_rejected:business_scope:"
               "business_scope_other_group_unit_masterbatch_claim",))
            self.c.commit()
            self.assertEqual(REDRAFT.reconcile_rejected_quality(self.c),
                             ["EML-SCOPE"])
            self.c.commit()
            self.assertEqual(REDRAFT.reconcile_rejected_quality(self.c),[])
            self.assertTrue(REDRAFT.eligible(self.c,"EML-SCOPE",requeued=True))
            self.assertEqual(self.c.execute("""SELECT count(*) FROM change_log
                WHERE entity_id='CUS-SCOPE' AND field=?""",
                (REDRAFT.QUALITY_RETRY_FIELD,)).fetchone()[0],1)


if __name__=="__main__":
    unittest.main()
