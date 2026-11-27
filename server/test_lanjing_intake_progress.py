"""Only synthetic intake/progress tests, no production DB or live site requests."""
from __future__ import annotations
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import customer_intake as INTAKE
import lanjing_intake_progress_service as PROGRESS
import lanjing_intake_research_service as WORKER


class IntakeProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="fake_intake_progress_")
        self.path=str(Path(self.tmp.name)/"fake.sqlite3")
        with self.db() as conn:
            db.init_db(conn)
            cid=INTAKE.submit(
                conn,
                INTAKE.cleaned(INTAKE.Lead(
                    company_name="Fictional Masterbatch Ltd",
                    website="https://fake-masterbatch.example",
                    country="India")),
                owner="usr_alex",source="manual_quick",direct=True,
            )["customer_id"]
            self.cid=cid
            conn.commit()

    def tearDown(self):
        self.tmp.cleanup()

    def db(self):
        return db.get_conn(self.path)

    def progress(self):
        with self.db() as c:
            return PROGRESS.project(c,self.cid)

    def test_official_basic_chemical_manufacture_not_additive_buying(self):
        profile=(
            "User-submitted notes are not evidence.\n"
            +PROGRESS.OFFICIAL_REPORT_MARKER+"\n"
            "任务：IRJ-SYNTHETIC；完成时间：2026-11-12 09:18；研究状态：done\n"
            +PROGRESS.OFFICIAL_REPORT_EXCERPTS+"\n"
            "- https://fake-masterbatch.example/： "
            "고품질 제품생산 기술연구 MA BDO THF PTMEG "
            "제58회 무역의 날\n"
            "联系人：新增待核验候选 0 个"
        )
        result=PROGRESS.first_party_report_category(
            profile,"fake-masterbatch.example","IRJ-SYNTHETIC")
        self.assertIn("BDO/PTMEG/THF",result)
        self.assertIn("非添加剂采购需求",result)
        self.assertEqual(
            PROGRESS.first_party_report_category(
                profile,"wrong-site.example","IRJ-SYNTHETIC"),"")
        self.assertEqual(
            PROGRESS.first_party_report_category(
                profile,"fake-masterbatch.example","IRJ-OTHER"),"")


    def test_verified_ptmeg_phone_card_proposes_only_uncertain_ao264_technical_question(self):
        with self.db() as c:
            WORKER.enqueue(c)
            job=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (self.cid,)).fetchone()["id"]
            c.execute("INSERT INTO products(code,name,category,aliases) "
                      "VALUES('AO-264','AO-264(BHT)','抗氧剂','BHT')")
            c.execute("INSERT INTO discovery_products(product_code,category,is_active) "
                      "VALUES('AO-264','Antioxidant',1)")
            profile=(PROGRESS.OFFICIAL_REPORT_MARKER+"\n"
                     "任务："+job+"；完成时间：2026-11-12 09:18；研究状态：done\n"
                     +PROGRESS.OFFICIAL_REPORT_EXCERPTS+"\n"
                     "- https://fake-masterbatch.example/： "
                     "고품질 제품생산 기술연구 MA BDO THF PTMEG\n"
                     "联系人：新增待核验候选 0 个")
            c.execute("UPDATE customers SET profile_md=? WHERE id=?",
                      (profile,self.cid))
            c.execute("UPDATE crm_intake_research_jobs "
                      "SET status='done',result_json=? WHERE customer_id=?",
                      (json.dumps({"official_evidence":1,"official_findings":[{
                          "site":"fake-masterbatch.example",
                          "company_type":"manufacturer",
                          "product_matches":[],"application_keywords":[]}]}),
                       self.cid))
            c.execute("INSERT INTO contacts(id,customer_id,name,role,phone,source,verify_result) "
                      "VALUES('CON-SYN','%s','K. Test','R&D Team',"
                      "'+82 10 1234 5678',"
                      "'Customer Intake business card:INT-SYN','待核验')" % self.cid)
            c.execute("INSERT INTO crm_intake_trial_jobs "
                      "(customer_id,stage,next_attempt_at,updated_at) "
                      "VALUES(?,'card_phone_research_deferred',"
                      "'2026-11-12 10:00:00','2026-11-12 09:00:00')",(self.cid,))
            c.commit()
        res=self.progress()
        self.assertEqual(res["state"],"intake_card_phone_procurement_research")
        fit=res["technical_application_opportunities"]
        self.assertEqual(len(fit),1)
        self.assertEqual(fit[0]["product_code"],"AO-264")
        self.assertEqual(fit[0]["status"],"industry_application_hypothesis")
        self.assertFalse(fit[0]["buyer_usage_confirmed"])
        self.assertFalse(fit[0]["specific_grade_confirmed"])
        self.assertEqual(res["product_evidence_count"],0)
        self.assertFalse(res["trial_ready_for_review"])
        self.assertFalse(res["ready_for_outreach"])
        import lanjing_verified_research_outreach_service as OUT
        import first_touch_evidence_brief as BRIEF
        with self.db() as c:
            catalog={"AO-264":{"category":"抗氧剂"}}
            offered=OUT._technical_supplier_hypothesis_offers(
                c,{"id":self.cid},catalog)
            self.assertEqual([x["code"] for x in offered],["AO-264"])
            self.assertFalse(offered[0]["buyer_purchase_confirmed"])
            draft=dict(
                ai_provider="codex",customer_id=self.cid,contact_id="CON-SYN",
                subject="AO-264 and PTMEG stabilization options",
                body_text="We can offer AO-264 as a possible stabilizer. "
                          "Does your PTMEG specification include BHT or another system?",
                ai_metadata_json=json.dumps({
                    "trial_inquiry_only":True,
                    "grounded_copy_evidence":{
                        "seller_offer_candidates":["AO-264"],
                        "technical_hypothesis_offer_codes":["AO-264"],
                        "evidence_confidence_policy":
                            "first_touch_grade_evidence_confidence_v2"}}))
            self.assertEqual(BRIEF.approval_grade_errors(c,draft),[])
            # A discovery hint being disabled is NOT the seller-product
            # master being retired. Real sellability is checked centrally.
            c.execute("UPDATE discovery_products SET is_active=0 "
                      "WHERE product_code='AO-264'")
            self.assertEqual(BRIEF.approval_grade_errors(c,draft),[])
            c.execute("UPDATE discovery_products SET is_active=1 "
                      "WHERE product_code='AO-264'")
            c.commit()
        self.assertEqual(res["procurement_research_status"],"not_started")
        with self.db() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            c.execute("""INSERT INTO crm_procurement_research(
                customer_id,version,status,attempt_count,next_due_at,
                created_at,updated_at)
                VALUES(?, 'synthetic-v1', 'done_no_buyer',1,
                       '2026-12-12 10:00:00',
                       '2026-11-12 10:00:00','2026-11-12 10:00:00')""",(self.cid,))
            c.execute("UPDATE discovery_products SET is_active=0 WHERE product_code='AO-264'")
            c.commit()
        followup=self.progress()
        self.assertEqual(followup["procurement_research_status"],"done_no_buyer")
        self.assertEqual(followup["procurement_next_due_at"],"2026-12-12 10:00:00")
        self.assertIn("冷却复查",followup["headline"])
        self.assertEqual(self.progress()["technical_application_opportunities"],[])

    def test_pending_progress_is_never_ready_for_outreach(self):
        result=self.progress()
        self.assertEqual(result["progress_percent"],20)
        self.assertEqual(result["completed"],1)
        self.assertEqual(result["state"],"queued")
        self.assertFalse(result["ready_for_outreach"])
        self.assertTrue(result["technical_hold"])

    def test_strong_official_grade_establishes_category_without_pretending_purchase(self):
        with self.db() as c:
            WORKER.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   result_json=? WHERE customer_id=?""",
                (json.dumps({
                    "official_evidence":2,
                    "official_findings":[{
                        "site":"https://fake-masterbatch.example/",
                        "company_type":None,"application_keywords":[],
                        "product_matches":[{
                            "product_code":"AO-1010","match_type":"strong",
                            "evidence":[{
                                "source_url":
                                  "https://fake-masterbatch.example/plastics/",
                                "published_grade_alias":"RIANOX 1010"
                            }]
                        }]
                    }]
                }),self.cid))
            c.commit()
        projected=self.progress()
        stages={s["key"]:s for s in projected["stages"]}
        self.assertTrue(stages["identity"]["done"])
        self.assertTrue(stages["official"]["done"])
        self.assertTrue(stages["industry"]["done"])
        self.assertIn("AO-1010",stages["industry"]["detail"])
        self.assertTrue(stages["product"]["done"])
        self.assertFalse(stages["buyer_contact"]["done"])
        self.assertFalse(projected["ready_for_outreach"])
        self.assertEqual(projected["progress_percent"],80)

    def test_missing_official_email_is_an_automated_dependency_not_manual(self):
        with self.db() as c:
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,last_error,updated_at)
                   VALUES(?,'contact_research_pending','2026-11-08 16:45:00',
                     'official_contact_missing_or_suppressed','2026-11-08 16:40:00')""",
                (self.cid,))
            c.commit()
        active=self.progress()
        self.assertEqual(active["state"],"auto_contact_research")
        self.assertTrue(active["next_action_scheduled"])
        self.assertNotIn("人工处理",active["next_action_owner"])
        with self.db() as c:
            c.execute(
                """UPDATE crm_intake_trial_jobs
                   SET stage='auto_deferred_no_contact',
                       next_attempt_at='2026-12-08 16:45:00'
                   WHERE customer_id=?""",(self.cid,))
            c.commit()
        later=self.progress()
        self.assertEqual(later["state"],"auto_contact_refresh_scheduled")
        self.assertTrue(later["next_action_scheduled"])
        self.assertEqual(later["auto_contact_next_check_at"],"2026-12-08 16:45:00")
        self.assertFalse(later["ready_for_outreach"])
        self.assertTrue(later["technical_hold"])

    def test_progress_displays_oversize_source_failure_not_false_category_rejection(self):
        with self.db() as c:
            WORKER.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human',attempts=3,
                    last_error='needs_manual_review: official document exceeds size cap'
                WHERE customer_id=?""",(self.cid,))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                (customer_id,stage,next_attempt_at,updated_at,last_error)
                VALUES(?,'needs_human','2026-11-04 11:00:00',
                       '2026-11-04 11:00:00','company_category_not_established')""",
                (self.cid,))
            c.commit()
        failed=self.progress()
        self.assertEqual(failed["progress_percent"],20)
        self.assertEqual(failed["state"],"official_oversize_fetch_failed")
        self.assertIn("页面超过",failed["headline"])
        self.assertIn("official document exceeds size cap",failed["trial_blocker_detail"])
        self.assertFalse(failed["ready_for_outreach"])
        with self.db() as c:
            c.execute("""UPDATE crm_intake_research_jobs SET status='retry',
                last_error='larger_official_html_ceiling_v1'
                WHERE customer_id=?""",(self.cid,))
            c.commit()
        queued=self.progress()
        self.assertEqual(queued["state"],"official_oversize_recovery_queued")
        self.assertIn("Worker",queued["next_action_owner"])
        self.assertEqual(queued["progress_percent"],20)
        self.assertFalse(queued["ready_for_outreach"])
        with self.db() as c:
            c.execute("""UPDATE crm_intake_research_jobs SET
                last_error='bounded_stream_semantic_html_v1'
                WHERE customer_id=?""",(self.cid,))
            c.commit()
        semantic=self.progress()
        self.assertEqual(semantic["state"],"official_oversize_recovery_queued")
        self.assertIn("流式",semantic["next_action_owner"])
        self.assertFalse(semantic["ready_for_outreach"])

    def test_missing_domain_is_not_misclassified_as_human_task(self):
        with self.db() as c:
            c.execute("UPDATE customers SET domain=NULL WHERE id=?",(self.cid,))
            WORKER.enqueue(c)
            c.execute("""INSERT INTO crm_intake_trial_jobs(
                 customer_id,stage,last_error,next_attempt_at,updated_at)
                 VALUES(?,'domain_research_pending',
                        'company_category_not_established',
                        '2026-11-09 11:00:00','2026-11-09 10:00:00')""",
                (self.cid,))
            c.commit()
        result=self.progress()
        self.assertEqual(result["state"],"auto_official_domain_research")
        self.assertTrue(result["next_action_scheduled"])
        self.assertFalse(result["ready_for_outreach"])
        with self.db() as c:
            c.execute("""UPDATE crm_intake_trial_jobs
                SET stage='auto_deferred_no_domain',
                    next_attempt_at='2026-11-23 11:00:00'
                WHERE customer_id=?""",(self.cid,))
            c.execute("""UPDATE crm_intake_research_jobs SET
                 status='auto_deferred',
                 last_error='official_company_domain_unverified',
                 due_at='2026-11-23 11:00:00'
                 WHERE customer_id=?""",(self.cid,))
            c.commit()
        deferred=self.progress()
        self.assertEqual(deferred["state"],"auto_official_domain_refresh_scheduled")
        self.assertEqual(deferred["next_retry_at"],"2026-11-23 11:00:00")
        self.assertFalse(deferred["ready_for_outreach"])

    def test_first_pass_generic_matches_do_not_imply_product_or_buyer_verified(self):
        with patch.object(WORKER,"get_conn",lambda:db.get_conn(self.path)),\
             patch.object(WORKER.SCOPE,"active_company",return_value="LANJING"):
            result=WORKER.run_once(research_fn=lambda url, products:{
                "website":"https://fake-masterbatch.example",
                "pages":[{
                    "url":"https://fake-masterbatch.example/contact",
                    "text":"Fake Masterbatch Ltd makes color masterbatch and UV film products",
                }],
                "contacts":[{
                    "email":"info@fake-masterbatch.example",
                    "source_type":"company_contact_page",
                    "source_url":"https://fake-masterbatch.example/contact",
                    "verification_status":"unverified","is_gateway":True,
                }],
                "company_type":"masterbatch",
                "application_keywords":["masterbatch"],
                "matches":[{
                    "product_code":"AO-168",
                    "match_type":"medium",
                    "evidence":[{
                        "source_url":"https://fake-masterbatch.example/contact",
                        "matched_terms":["masterbatch"]
                    }],
                }],
                "contact_research_status":"general_contact_only",
                "errors":[],
            })
        self.assertEqual(result["action"],"researched")
        actual=self.progress()
        self.assertEqual(actual["completed"],3)
        self.assertEqual(actual["progress_percent"],60)
        self.assertEqual(actual["state"],"evidence_gap")
        self.assertFalse(actual["stages"][3]["done"])
        self.assertFalse(actual["stages"][4]["done"])
        self.assertEqual(actual["official_contact_candidates"],1)
        self.assertFalse(actual["ready_for_outreach"])
        self.assertEqual(len(actual["missing"]),2)

    def test_specific_official_evidence_and_verified_named_buyer_progress_not_release(self):
        self.test_first_pass_generic_matches_do_not_imply_product_or_buyer_verified()
        with self.db() as c:
            job=c.execute("SELECT id,result_json FROM crm_intake_research_jobs").fetchone()
            data=json.loads(job["result_json"])
            data["official_findings"][0]["product_matches"]=[{
                "product_code":"HALS-770","match_type":"strong",
                "evidence":[{"source_url":"https://fake-masterbatch.example/products",
                             "matched_terms":["HALS-770"]}],
            }]
            c.execute("UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",
                      (json.dumps(data),job["id"]))
            c.execute("""UPDATE contacts SET name='Fake Buyer',role='Procurement',
                role_class='采购',verify_result='通过',email_mx=1,
                verified_at='2026-10-30 10:00:00',is_do_not_send=0
                WHERE customer_id=?""",(self.cid,))
            c.commit()
        r=self.progress()
        self.assertEqual(r["progress_percent"],100)
        self.assertEqual(r["state"],"review_required")
        self.assertTrue(r["eligible_for_manual_admission_review"])
        self.assertFalse(r["ready_for_outreach"])
        self.assertEqual(r["customer_excluded"],True)

    def test_unrelated_or_suppressed_company_not_counted_as_progress(self):
        with self.db() as c:
            c.execute("UPDATE customers SET excluded=1,exclude_reason='do_not_contact' WHERE id=?",
                      (self.cid,))
            c.commit()
        r=self.progress()
        self.assertEqual(r["state"],"blocked")
        self.assertFalse(r["technical_hold"])
        self.assertFalse(r["ready_for_outreach"])


    def test_official_manufacturer_film_category_qualified_for_first_touch(self):
        self.test_first_pass_generic_matches_do_not_imply_product_or_buyer_verified()
        with self.db() as c:
            job=c.execute("SELECT id,result_json FROM crm_intake_research_jobs").fetchone()
            evidence=json.loads(job["result_json"])
            evidence["official_findings"][0]["company_type"]="manufacturer"
            evidence["official_findings"][0]["application_keywords"]=["polypropylene","film"]
            c.execute("UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",
                      (json.dumps(evidence),job["id"]))
            c.commit()
        result=self.progress()
        self.assertEqual(result["progress_percent"],60)
        self.assertTrue(result["stages"][2]["done"])
        self.assertFalse(result["stages"][3]["done"])
        self.assertFalse(result["stages"][4]["done"])
        self.assertFalse(result["ready_for_outreach"])

    def test_generic_manufacturer_does_not_prove_application(self):
        self.test_first_pass_generic_matches_do_not_imply_product_or_buyer_verified()
        with self.db() as c:
            job=c.execute("SELECT id,result_json FROM crm_intake_research_jobs").fetchone()
            evidence=json.loads(job["result_json"])
            evidence["official_findings"][0]["company_type"]="manufacturer"
            evidence["official_findings"][0]["application_keywords"]=[]
            c.execute("UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",
                      (json.dumps(evidence),job["id"]))
            c.commit()
        result=self.progress()
        self.assertEqual(result["progress_percent"],40)
        self.assertFalse(result["stages"][2]["done"])


if __name__=="__main__":
    unittest.main()
