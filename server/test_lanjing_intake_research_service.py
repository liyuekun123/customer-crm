"""Research-only intake worker tests: isolated fake DB and fake homepage fetch."""
import os
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import customer_intake as INTAKE
import crm_contact_research_service as CONTACT
import lanjing_intake_research_service as RESEARCH


class IntakeResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="lanjing_fake_intake_research_")
        self.path=str(Path(self.tmp.name)/"fake.sqlite3")
        with sqlite3.connect(self.path) as c:
            c.row_factory=sqlite3.Row
            db.init_db(c)
        self.use_db=patch.object(RESEARCH,"get_conn",lambda:db.get_conn(self.path))
        self.use_company=patch.object(RESEARCH.SCOPE,"active_company",
                                      return_value="LANJING")
        self.use_db.start()
        self.use_company.start()

    def tearDown(self):
        self.use_company.stop()
        self.use_db.stop()
        self.tmp.cleanup()

    def conn(self):
        return db.get_conn(self.path)

    def create(self,*,domain="https://fake-mb.example",country="India",evidence_urls=None):
        with self.conn() as c:
            vals=INTAKE.cleaned(INTAKE.Lead(company_name="Fake MB Ltd",
                               website=domain,country=country,
                               evidence_urls=list(evidence_urls or [])))
            item=INTAKE.submit(c,vals,owner="usr_alex",
                               source="manual_quick",direct=True)
            c.commit()
            return item["customer_id"]

    @staticmethod
    def fake_research(url,products):
        assert url == "fake-mb.example"  # no untrusted source-note URLs
        return {
            "website":"https://fake-mb.example",
            "pages":[{
                "url":"https://fake-mb.example/contact",
                "text":"Fake MB Ltd masterbatch official contact info@fake-mb.example"
            }],
            "contacts":[{
                "email":"info@fake-mb.example",
                "source_type":"company_contact_page",
                "source_url":"https://fake-mb.example/contact",
                "verification_status":"unverified",
                "is_gateway":True,
            }],
            "contact_research_status":"general_contact_only",
            "company_type":"masterbatch",
            "application_keywords":["film"],
            "matches":[],
            "errors":[],
        }

    def _make_false_foreign_company_site(self, *, owner_domain_actor="lanjing_intake_research_worker",
                                         add_contact=False):
        cid=self.create(domain=None,country="South Korea")
        foreign_domain="synthetic-example.jp"
        with self.conn() as c:
            RESEARCH.enqueue(c)
            row=c.execute(
                "SELECT profile_md FROM customers WHERE id=?",
                (cid,)).fetchone()
            original=str(row[0] or "")
            report=(RESEARCH.REPORT_MARKER+
                    "\n任务：IRJ-SYNTHETIC；官网调查摘要：\n"
                    "- https://synthetic-example.jp/：FAKE MB LTD 株式会社 "
                    "東京都千代田区 会社概要 化粧品製造\n")
            c.execute(
                """UPDATE customers SET domain=?,profile_md=?
                   WHERE id=?""",(foreign_domain,original+"\n\n"+report,cid))
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=2,result_json=? WHERE customer_id=?""",
                (json.dumps({"status":"non_actionable_contact_only",
                  "official_evidence":2,
                  "official_findings":[{
                    "site":foreign_domain,"company_type":None,
                    "application_keywords":[],"product_matches":[],
                    "pages_read":3}]
                }),cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'needs_human','company_category_not_established',?,?)""",
                (cid,db.now_str(),db.now_str()))
            import services as SV
            SV.log_change(
                c,"customers",cid,"domain",None,foreign_domain,
                reason="synthetic autofound same-name site",
                actor=owner_domain_actor)
            if add_contact:
                c.execute(
                    """INSERT INTO contacts(
                        id,customer_id,email,source,
                        verify_result,is_do_not_send)
                       VALUES(?,?,?,'External Agent API:third_party','待核验',0)""",
                    ("CON-SYNTH",cid,"fake@synthetic-example.jp"))
            c.commit()
        return cid

    def test_cross_country_autorepair_invalidates_only_worker_owned_soft_hold(self):
        cid=self._make_false_foreign_company_site()
        with self.conn() as c:
            self.assertEqual(
                RESEARCH.requeue_wrong_country_official_domains(c),[cid])
            self.assertEqual(RESEARCH.requeue_wrong_country_official_domains(c),[])
            customer=c.execute(
                "SELECT domain,profile_md,excluded,status FROM customers "
                "WHERE id=?",(cid,)).fetchone()
            self.assertIsNone(customer["domain"])
            self.assertEqual(customer["excluded"],1)
            self.assertEqual(customer["status"],"待背调")
            self.assertNotIn(RESEARCH.REPORT_MARKER,customer["profile_md"])
            self.assertIn(
                RESEARCH.INVALIDATED_COUNTRY_REPORT_MARKER,
                customer["profile_md"])
            self.assertIn("東京都",customer["profile_md"])  # audit preserved
            job=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs"
                " WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(job),
                             ("retry",2,"intake_domain_country_conflict_retry"))
            trial=c.execute(
                "SELECT stage,last_error FROM crm_intake_trial_jobs "
                "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(trial),(
                "auto_deferred_no_domain",
                "company_category_not_established"))
            self.assertEqual(
                RESEARCH._blocked_country_conflict_hosts(c,cid),
                ["synthetic-example.jp"])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log "
                "WHERE field='country_identity_conflict_autorepair'"
            ).fetchone()[0],1)
            observed=[]
            def candidate_search(identity,*,country):
                observed.append(identity)
                return {"status":"unresolved","diagnostics":{}}
            ret=RESEARCH.resolve_missing_domain(
                c,dict(c.execute("SELECT * FROM customers WHERE id=?",
                                 (cid,)).fetchone()),
                resolver=candidate_search)
            self.assertFalse(ret["ok"])
            self.assertEqual(
                observed[0]["blocked_country_conflict_hosts"],
                ["synthetic-example.jp"])

    def test_cross_country_autorepair_does_not_modify_human_owned_domain(self):
        cid=self._make_false_foreign_company_site(owner_domain_actor="web")
        with self.conn() as c:
            self.assertEqual(RESEARCH.requeue_wrong_country_official_domains(c),[])
            self.assertEqual(c.execute(
                "SELECT domain FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],"synthetic-example.jp")
            self.assertEqual(c.execute(
                "SELECT status FROM crm_intake_research_jobs "
                "WHERE customer_id=?",(cid,)
            ).fetchone()[0],"done")

    def test_cross_country_autorepair_never_discards_existing_contact(self):
        cid=self._make_false_foreign_company_site(add_contact=True)
        with self.conn() as c:
            self.assertEqual(RESEARCH.requeue_wrong_country_official_domains(c),[])
            self.assertEqual(c.execute(
                "SELECT domain FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],"synthetic-example.jp")

    def test_korean_card_uses_local_company_registry_queries_without_24h_wait(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_customer_intake
                   SET notes='Synthetic Korean business card, name and email'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='auto_deferred',attempts=5,
                       due_at='2099-01-01 23:16:46',
                       last_error='official_company_domain_unverified'
                   WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(
                RESEARCH.requeue_korean_local_registry_strategy(c),[cid])
            self.assertEqual(RESEARCH.requeue_korean_local_registry_strategy(c),[])
            j=c.execute(
                "SELECT status,attempts,last_error,due_at "
                "FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(j["status"],"retry")
            self.assertEqual(j["attempts"],5)
            self.assertEqual(j["last_error"],"intake_korean_local_registry_retry")
            self.assertNotEqual(j["due_at"],"2099-01-01 23:16:46")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)
            queries=RESEARCH._alternate_official_domain_queries(
                "Synthetic Korean Materials Ltd","South Korea")
            self.assertTrue(any("사업자등록" in q for q in queries))
            self.assertTrue(any("홈페이지" in q for q in queries))
            self.assertFalse(any("화성시" in q for q in queries))
            # The specific city must come from actual source evidence, not
            # from a global assumption about all Korean customers.

    def test_korean_card_context_one_time_without_send(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                "UPDATE crm_customer_intake SET notes=? WHERE customer_id=?",
                ("Business card 名片. 候选联系人：P3；姓名：S.J.LEE / 假名；"
                 "岗位：Manager；电话：82-10-1234-5678\\n"
                 "Original note masterbatch unverified",cid))
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='auto_deferred',attempts=5,
                       due_at='2099-01-01 10:00:00',
                       last_error='official_company_domain_unverified'
                   WHERE customer_id=?""",(cid,))
            import services as SV
            jid=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()[0]
            SV.log_change(c,"crm_intake_research_jobs",jid,
                          "korean_local_registry_query_recovery",
                          "old","used",actor="synthetic_test")
            queries=RESEARCH._korean_card_context_queries(c,cid,"Fake MB Ltd")
            self.assertEqual(len(queries),2)
            self.assertIn("S.J.LEE",queries[0])
            self.assertIn("masterbatch",queries[1])
            self.assertEqual(RESEARCH.requeue_korean_card_context_once(c),[cid])
            self.assertEqual(RESEARCH.requeue_korean_card_context_once(c),[])
            row=c.execute(
                "SELECT status,attempts,last_error,due_at "
                "FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(row["status"],"retry")
            self.assertEqual(row["attempts"],5)
            self.assertEqual(row["last_error"],"intake_korean_card_context_retry")
            self.assertNotEqual(row["due_at"],"2099-01-01 10:00:00")
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",
                (cid,)).fetchone()[0],1)

    def test_website_research_continues_after_card_first_draft_released_hold(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE customers SET status='待开发',excluded=0,
                   exclude_reason=NULL WHERE id=?""",(cid,))
            import services as SV
            SV.log_change(
                c,"crm_intake_trial_jobs",cid,
                "card_independent_website_recovery",
                "auto_deferred_no_domain","card_first_touch_pending",
                reason="synthetic card from original intake",
                actor="lanjing_intake_trial_worker")
            c.commit()
            customer=RESEARCH._valid_customer(c,cid)
            self.assertIsNotNone(customer)
            self.assertIsNone(customer["domain"])
            fake=lambda identity,*,country:{
                "status":"verified",
                "resolution":{
                    "domain":"synthetic-korean-materials.kr",
                    "confidence":"high",
                    "evidence":{"homepage_match":True,
                                "website_pages_checked":2}},
                "diagnostics":{"candidate_checks":[]}}
            result=RESEARCH.resolve_missing_domain(
                c,customer,resolver=fake)
            self.assertTrue(result["ok"],result)
            self.assertEqual(c.execute(
                "SELECT domain FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],"synthetic-korean-materials.kr")
            self.assertEqual(c.execute(
                "SELECT status FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],"待开发")
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox"
            ).fetchone()[0],0)

    def test_korean_local_retry_is_bounded_when_no_new_first_party_identity(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='running',attempts=6,
                       last_error='intake_korean_local_registry_retry'
                   WHERE customer_id=?""",(cid,))
            job=dict(c.execute(
                "SELECT * FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone())
            result=RESEARCH._mark_failure(
                c,job,"official_company_domain_unverified",
                current=RESEARCH._now())
            self.assertEqual(result,"auto_deferred")
            self.assertEqual(c.execute(
                "SELECT status FROM crm_intake_research_jobs"
                " WHERE customer_id=?",(cid,)
            ).fetchone()[0],"auto_deferred")

    def test_korean_trade_day_false_trader_reclassification_is_once_and_sourced(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                "UPDATE customers SET domain='synthetic-chemical.kr' "
                "WHERE id=?",(cid,))
            job=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            report=(
                RESEARCH.REPORT_MARKER+
                "\\n任务："+job["id"]+"；完成时间：2026-11-12 09:18；"
                "研究状态：non_actionable_contact_only\\n"
                "官网来源摘要（原文截取，非采购结论）：\\n"
                "- https://synthetic-chemical.kr/： "
                "코리아 화학 고품질 제품생산 MA BDO THF PTMEG "
                "제58회 무역의 날\\n"
                "联系人：新增待核验候选 0 个")
            report=report.replace(chr(92)+"n",chr(10))
            c.execute(
                "UPDATE customers SET profile_md=? WHERE id=?",
                (report,cid))
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='done',attempts=8,result_json=?
                   WHERE customer_id=?""",
                (json.dumps({"official_evidence":2,
                    "official_findings":[{
                        "site":"synthetic-chemical.kr",
                        "company_type":"trader",
                        "product_matches":[],"application_keywords":[]}
                    ]}),cid))
            c.commit()
            self.assertEqual(
                RESEARCH.requeue_false_korean_trade_day_type_once(c),[cid])
            self.assertEqual(
                RESEARCH.requeue_false_korean_trade_day_type_once(c),[])
            row=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs "
                "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(row),(
                "retry",8,"korean_trade_day_type_reclassification"))
            self.assertEqual(c.execute(
                "SELECT count(*) FROM change_log WHERE "
                "field='korean_trade_day_type_false_positive_recovery'"
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox WHERE customer_id=?",
                (cid,)).fetchone()[0],0)

    def test_country_tld_prior_recovery_requires_unchecked_stored_candidate(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                "UPDATE customers SET name='Korea ABC Co., Ltd.' "
                "WHERE id=?",(cid,))
            history={"domain_resolution_attempts":[
                {"rejected":[
                    {"url":"https://korabc.co.kr/",
                     "reason":"website_identity_mismatch","score":4}]},
                {"candidate_checks":[
                    {"url":"https://en.wikipedia.org/",
                     "decision":"homepage_identity_mismatch"},
                    {"url":"https://koreabc.co.kr/",
                     "decision":"official_site_unreadable"}],
                 "rejected":[
                    {"url":"https://koreabc.co.kr/",
                     "reason":"official_site_unreadable"}]},
            ]}
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='auto_deferred',attempts=7,result_json=?,
                       due_at='2099-01-01 12:00:00',
                       last_error='official_company_domain_unverified'
                   WHERE customer_id=?""",
                (json.dumps(history),cid))
            j=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",j["id"],
                "short_name_deep_page_probe_recovery",
                "old_scheme","one_recheck",
                reason="synthetic single completed old recovery",
                actor="lanjing_intake_research_worker")
            c.commit()
            self.assertEqual(
                RESEARCH.requeue_country_tld_prior_candidate_once(c),[cid])
            self.assertEqual(
                RESEARCH.requeue_country_tld_prior_candidate_once(c),[])
            updated=c.execute(
                "SELECT status,attempts,last_error,due_at "
                "FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(updated["status"],"retry")
            self.assertEqual(updated["attempts"],7)
            self.assertEqual(updated["last_error"],
                             "intake_country_tld_prior_retry")
            self.assertNotEqual(updated["due_at"],"2099-01-01 12:00:00")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log "
                "WHERE field='country_tld_prior_candidate_recovery'"
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE customer_id=?",
                (cid,)).fetchone()[0],0)

    def test_prior_candidate_rechecks_short_name_country_domain_not_wikipedia(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("UPDATE customers SET name='Korea ABC Co., Ltd.' "
                      "WHERE id=?",(cid,))
            c.execute(
                """UPDATE crm_intake_research_jobs SET result_json=?
                   WHERE customer_id=?""",(
                json.dumps({"domain_resolution_attempts":[{
                    "rejected":[
                        {"url":"https://en.wikipedia.org/wiki/Korea",
                         "reason":"weak_search_identity_match"},
                        {"url":"https://korabc.co.kr/",
                         "reason":"website_identity_mismatch","score":4},
                        {"url":"https://koreabc.co.kr/about",
                         "reason":"weak_search_identity_match"},
                        {"url":"https://unrelated-chem.example/",
                         "reason":"website_identity_mismatch","score":4},
                    ]}]}),cid))
            c.commit()
            result=RESEARCH._prior_weak_official_candidates(
                c,cid,country="South Korea")
            self.assertEqual(result,[
                "https://korabc.co.kr/",
                "https://koreabc.co.kr/about"])
            self.assertFalse(any("wikipedia" in x for x in result))

    def test_short_korean_brand_unreadable_site_can_retry_new_strategy_once(self):
        cid=self.create(domain=None,country="South Korea")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                "UPDATE customers SET name=? WHERE id=?",
                ("Korea ABC Co., Ltd.",cid))
            previous={
                "domain_resolution_attempts":[
                    {"status":"unresolved",
                     "rejected":[
                         {"url":"https://korabc.co.kr/",
                          "reason":"official_site_unreadable"},
                         {"url":"https://korabc.co.kr/about",
                          "reason":"weak_search_identity_match"}],
                     "source_evidence":[]}],
            }
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='auto_deferred',attempts=6,
                       last_error='official_company_domain_unverified',
                       due_at='2099-11-13 07:41:13',
                       result_json=? WHERE customer_id=?""",
                (json.dumps(previous),cid))
            c.commit()
            self.assertEqual(
                RESEARCH.requeue_short_company_name_site_path_recovery(c),
                [cid])
            self.assertEqual(
                RESEARCH.requeue_short_company_name_site_path_recovery(c),
                [])
            row=c.execute(
                "SELECT status,attempts,due_at,last_error,result_json "
                "FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(row["status"],"retry")
            self.assertEqual(row["attempts"],6)
            self.assertEqual(row["last_error"],"intake_short_name_deep_site_retry")
            self.assertNotEqual(row["due_at"],"2099-11-13 07:41:13")
            self.assertIn("official_site_unreadable",row["result_json"])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE "
                "field='short_name_deep_page_probe_recovery'"
            ).fetchone()[0],1)
            self.assertIsNone(c.execute(
                "SELECT domain FROM customers WHERE id=?",(cid,)
            ).fetchone()[0])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE customer_id=?",
                (cid,)).fetchone()[0],0)

    def test_secondary_directory_search_hits_remain_non_official(self):
        data={
            "ok":False,"resolver_status":"unresolved",
            "reason":"official_company_domain_unverified",
            "diagnostics":{
                "secondary_source_candidates":[
                    {"host":"emis.com","url":"https://www.emis.com/company/a",
                     "verification":"search_result_hint_only"},
                    {"host":"directory.example","url":"https://directory.example/a",
                     "verification":"search_result_hint_only"}],
                "source_evidence":[
                    {"url":"https://directory.example/a",
                     "decision":"source_fetch_failed","error_type":"ValueError",
                     "error_code":"evidence_http_status_403",
                     "fetch_attempted":True}],
            },
        }
        audit=RESEARCH._domain_resolution_audit(data)
        self.assertEqual(len(audit["secondary_source_candidates"]),2)
        self.assertEqual(audit["secondary_source_candidates"][0]["verification"],
                         "search_result_hint_only")
        self.assertEqual(audit["source_evidence"][0]["error_code"],
                         "evidence_http_status_403")
        self.assertEqual(audit["status"],"unresolved")
        self.assertFalse(audit["candidate_domain"])

    def test_long_first_party_result_remains_valid_json_and_preserves_category(self):
        # Multiple homepage/www aliases and long product-match explanations
        # previously exceeded 15,000 chars and were truncated mid-token.
        matches=[{
            "product_code":"AO-"+str(1000+i),
            "match_type":"medium",
            "evidence":[{
                "source_url":"https://fake-mb.example/additive-masterbatches/",
                "page_type":"products","match_type":"medium",
                "reason":"real published application " * 35,
                "matched_terms":["masterbatch","polymer","plastics"],
            }],
        } for i in range(20)]
        finding={
            "site":"fake-mb.example","company_type":"masterbatch",
            "application_keywords":["masterbatch","plastics","film"],
            "product_matches":matches,
            "application_page_excerpts":[{
                "source_url":"https://fake-mb.example/additive-masterbatches/",
                "excerpt":"Synthetic first-party industry page "*40,
                "evidence_type":"official_product_page_excerpt",
                "buyer_purchase_proven":False,
            } for _ in range(4)],
            "pages_read":5,
        }
        summary={
            "status":"contact_candidate_pending_verification",
            "created_contacts":1,
            "official_evidence":5,
            "official_findings":[finding,finding,finding],
            "domain_resolution_attempts":[],
            "research_only":True,"outbound_created":False,
        }
        raw=json.dumps(summary,ensure_ascii=False)
        self.assertGreater(len(raw),RESEARCH.RESEARCH_JSON_BUDGET)
        saved=RESEARCH._bounded_research_json(summary)
        self.assertLessEqual(len(saved),RESEARCH.RESEARCH_JSON_BUDGET)
        out=json.loads(saved)
        self.assertTrue(out["result_compacted"])
        self.assertEqual(out["official_evidence"],5)
        self.assertEqual(out["official_findings"][0]["company_type"],
                         "masterbatch")
        self.assertEqual(out["official_findings"][0]["site"],
                         "fake-mb.example")
        self.assertEqual(out["official_findings"][0]["product_matches"][0]
                         ["evidence"][0]["source_url"],
                         "https://fake-mb.example/additive-masterbatches/")
        self.assertFalse(out["outbound_created"])
        # The compacted output must remain usable by the 5-stage projector.
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   result_json=? WHERE customer_id=?""",(saved,cid))
            c.commit()
            import lanjing_intake_progress_service as PROGRESS
            progress=PROGRESS.project(c,cid)
            self.assertTrue(all(s["done"] for s in progress["stages"][:3]))
            self.assertGreaterEqual(progress["progress_percent"],60)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox")
                             .fetchone()[0],0)

    def test_legacy_truncated_research_json_requeues_once_without_releasing_hold(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            broken='{"status":"researched","evidence":"'+("x"*15000)
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='done',attempts=1,result_json=?,last_error=NULL
                   WHERE customer_id=?""",(broken[:15000],cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,attempts,next_attempt_at,last_error,
                   updated_at)
                   VALUES(?,'needs_human',0,?,
                     'company_category_not_established',?)""",
                (cid,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_invalid_research_json(c),[cid])
            self.assertEqual(RESEARCH.requeue_invalid_research_json(c),[])
            j=c.execute(
                """SELECT status,attempts,last_error FROM
                   crm_intake_research_jobs WHERE customer_id=?""",
                (cid,)).fetchone()
            self.assertEqual(tuple(j),(
                "retry",1,"invalid_research_json_retry"))
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE field='invalid_research_json_recovery'"""
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
                (cid,)).fetchone()[0],"needs_human")
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_valid_15k_research_json_is_not_requeued(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   result_json=? WHERE customer_id=?""",
                (json.dumps({"official_evidence":2,
                             "official_findings":[{"site":"fake-mb.example",
                                   "company_type":"masterbatch",
                                   "application_keywords":["masterbatch"]}]}),
                 cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',?,
                     'company_category_not_established',?)""",
                (cid,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_invalid_research_json(c),[])

    def test_intake_known_country_sets_iana_timezone_without_outreach(self):
        cid=self.create(country="Jordan")
        with self.conn() as c:
            customer=c.execute(
                "SELECT country,tz,excluded,status FROM customers WHERE id=?",
                (cid,)).fetchone()
            self.assertEqual(customer["country"],"Jordan")
            self.assertEqual(customer["tz"],"Asia/Amman")
            self.assertEqual(customer["excluded"],1)
            self.assertEqual(customer["status"],"待背调")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_missing_country_runs_independent_site_research_not_zero_search(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
            calls=[]
            result=RESEARCH.resolve_missing_domain(
                c,customer,resolver=lambda *a,**k:calls.append((a,k)) or {})
        self.assertEqual(result["reason"],"official_company_domain_unverified")
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][1]["country"],"")

    def _add_synthetic_original_card_email(self, conn, cid, email):
        intake=conn.execute(
            "SELECT id FROM crm_customer_intake WHERE customer_id=?",
            (cid,)).fetchone()["id"]
        conn.execute("""INSERT INTO contacts(
            id,customer_id,name,role,email,source,notes,is_do_not_send,
            email_status)
            VALUES('CON-FICTION-CARD',?,'Person From Historical Card',
                   'Technical Manager',?,?,
                   '历史展会名片（仅内部线索，未独立核验）',1,'unverified')""",
            (cid,email,"Customer Intake business card:"+intake))

    def test_card_business_domain_is_search_hint_then_verified_geo(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(
                c,cid,"named@fake-mb.com.tr")
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
            hint=RESEARCH._original_card_country_hint(c,cid)
            self.assertEqual(hint,{"domain":"fake-mb.com.tr",
                                   "country":"土耳其","tz":"Europe/Istanbul"})
            called=[]
            def resolver(identity,*,country):
                called.append((identity,country))
                return {"status":"verified","resolution":{
                    "domain":"fake-mb.com.tr","confidence":"high",
                    "evidence":{"homepage_match":True,
                                "website_pages_checked":2,
                                "office_geo":{
                                    "country":"土耳其","tz":"Europe/Istanbul",
                                    "source_url":"https://fake-mb.com.tr/contact",
                                    "excerpt":"Address: Istanbul, Turkey",
                                    "evidence_kind":
                                        "verified_first_party_office_address"}}},
                    "diagnostics":{"search_calls":1}}
            result=RESEARCH.resolve_missing_domain(c,customer,resolver=resolver)
            self.assertTrue(result["ok"],result)
            self.assertTrue(result["card_country_hint_verified"])
            self.assertEqual(called[0][1],"土耳其")
            self.assertEqual(called[0][0]["company_name"],"Fake MB Ltd")
            actual=c.execute("SELECT domain,country,tz FROM customers WHERE id=?",
                             (cid,)).fetchone()
            self.assertEqual(tuple(actual),(
                "fake-mb.com.tr","土耳其","Europe/Istanbul"))
            import services as SV
            self.assertEqual(SV.tz_for(actual["country"],actual["tz"]),
                             "Europe/Istanbul")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE entity='customers'"
                " AND entity_id=? AND field IN ('country','tz')",(cid,)
                ).fetchone()[0],2)

    def test_generic_com_card_gets_country_only_from_verified_office(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(
                c,cid,"named@fake-mb.com")
            row=dict(c.execute("SELECT * FROM customers WHERE id=?",(cid,)
                              ).fetchone())
            self.assertEqual(RESEARCH._original_card_business_domain(c,cid),
                             "fake-mb.com")
            self.assertIsNone(RESEARCH._original_card_country_hint(c,cid))
            def official(identity,*,country):
                self.assertEqual(country,"")
                self.assertEqual(identity["card_email_domain_candidate_url"],
                                 "https://fake-mb.com/")
                return {"status":"verified","resolution":{
                    "domain":"fake-mb.com","confidence":"high","evidence":{
                        "homepage_match":True,"website_pages_checked":2,
                        "office_geo":{
                            "country":"美国","tz":"America/Chicago",
                            "evidence_kind":"verified_first_party_office_address",
                            "source_url":"https://fake-mb.com/contact",
                            "excerpt":"Headquarters: Houston, Texas 77001, USA"}}}}
            result=RESEARCH.resolve_missing_domain(c,row,resolver=official)
            self.assertTrue(result["ok"],result)
            self.assertEqual(tuple(c.execute(
                "SELECT domain,country,tz FROM customers WHERE id=?",
                (cid,)).fetchone()),
                ("fake-mb.com","美国","America/Chicago"))

    def test_unverified_personal_card_and_same_name_search_cannot_change_geo(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(
                c,cid,"somebody@gmail.com")
            row=dict(c.execute("SELECT * FROM customers WHERE id=?",
                               (cid,)).fetchone())
            self.assertIsNone(RESEARCH._original_card_business_domain(c,cid))
            def search_result(identity,*,country):
                self.assertEqual(country,"")
                return {"status":"verified","resolution":{
                    "domain":"same-name-other.com","confidence":"high",
                    "evidence":{"homepage_match":True,"website_pages_checked":2,
                     "office_geo":{
                         "country":"意大利","tz":"Europe/Rome",
                         "evidence_kind":"verified_first_party_office_address",
                         "source_url":"https://same-name-other.com/contact",
                         "excerpt":"Address: Milan, Italy"}}}}
            result=RESEARCH.resolve_missing_domain(c,row,resolver=search_result)
            self.assertEqual(result["reason"],
                             "company_first_party_site_not_linked_to_card")
            self.assertEqual(tuple(c.execute(
                "SELECT domain,country,tz FROM customers WHERE id=?",
                (cid,)).fetchone()),(None,None,None))

    def test_old_country_missing_generic_com_requeues_once_without_outreach(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(c,cid,"named@fake-mb.com")
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human',last_error='country_missing',
                    attempts=1 WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_card_country_hint_once(c),[])
            self.assertEqual(RESEARCH.requeue_unresearched_country_once(c),[cid])
            self.assertEqual(RESEARCH.requeue_unresearched_country_once(c),[])
            self.assertEqual(c.execute(
                "SELECT attempts FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox"
                ).fetchone()[0],0)

    def test_card_hint_cannot_promote_wrong_or_unreadable_website(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(
                c,cid,"named@fake-mb.com.tr")
            customer=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
            for wrong in ({"status":"verified","resolution":{
                    "domain":"other-brand.com.tr","confidence":"high",
                    "evidence":{"homepage_match":True,
                                "website_pages_checked":2}}},
                    {"status":"verified","resolution":{
                    "domain":"fake-mb.com.tr","confidence":"high",
                    "evidence":{"homepage_match":False,
                                "website_pages_checked":0}}}):
                result=RESEARCH.resolve_missing_domain(
                    c,customer,resolver=lambda *a,**k:wrong)
                self.assertFalse(result["ok"],result)
            self.assertEqual(tuple(c.execute(
                "SELECT domain,country,tz FROM customers WHERE id=?",
                (cid,)).fetchone()),(None,None,None))

    def test_no_country_guess_from_agent_only_or_conflicting_card_domains(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            c.execute("""INSERT INTO contacts(
                id,customer_id,email,source,notes)
                VALUES('CON-EXTERNAL-SYNTH',?,'external@other.com.tr',
                    'External Agent API:unverified','agent provided address')""",
                (cid,))
            self.assertIsNone(RESEARCH._original_card_country_hint(c,cid))
            self._add_synthetic_original_card_email(
                c,cid,"person@fake-mb.com.tr")
            self.assertEqual(RESEARCH._original_card_country_hint(c,cid)[
                "domain"],"fake-mb.com.tr")
            c.execute("""INSERT INTO contacts(
                 id,customer_id,email,source,notes)
                 VALUES('CON-CARD-TWO',?,'person@second-brand.co.kr',
                     'Customer Intake business card:INT-FICTION',
                     '历史展会名片（仅内部线索）')""",(cid,))
            self.assertIsNone(RESEARCH._original_card_country_hint(c,cid))

    def test_old_country_missing_card_is_requeued_once_not_sent(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(
                c,cid,"named@fake-mb.com.tr")
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human',last_error='country_missing',
                    attempts=1 WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_card_country_hint_once(c),[cid])
            self.assertEqual(RESEARCH.requeue_card_country_hint_once(c),[])
            row=c.execute("""SELECT status,attempts,last_error
                FROM crm_intake_research_jobs WHERE customer_id=?""",
                (cid,)).fetchone()
            self.assertEqual(tuple(row),("retry",1,
                               RESEARCH.CARD_COUNTRY_HINT_RECOVERY_VERSION))
            self.assertEqual(tuple(c.execute(
                "SELECT country,tz,domain FROM customers WHERE id=?",
                (cid,)).fetchone()),(None,None,None))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_old_poisoned_search_retries_exact_card_site_once(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(
                c,cid,"named@fake-mb.com.tr")
            RESEARCH.enqueue(c)
            records=[
              {"reason":"country_missing","source_fetches":0},
              {"reason":"official_company_domain_unverified",
               "source_fetches":0,"site_checks":0,"search_calls":2}]
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human',last_error='official_company_domain_unverified',
                    attempts=3,result_json=? WHERE customer_id=?""",
                (json.dumps({"domain_resolution_attempts":records}),cid))
            c.commit()
            self.assertEqual(RESEARCH.requeue_card_direct_site_once(c),[cid])
            self.assertEqual(RESEARCH.requeue_card_direct_site_once(c),[])
            r=c.execute("""SELECT status,attempts,last_error
                   FROM crm_intake_research_jobs WHERE customer_id=?""",
                   (cid,)).fetchone()
            self.assertEqual(tuple(r),("retry",3,
                                       RESEARCH.CARD_DIRECT_SITE_RECOVERY_VERSION))
            self.assertEqual(tuple(c.execute(
                "SELECT domain,country,tz FROM customers WHERE id=?",
                (cid,)).fetchone()),(None,None,None))
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox"
                ).fetchone()[0],0)

    def test_old_fakeip_card_recovery_is_idempotent_and_audited(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self._add_synthetic_original_card_email(c,cid,
                                                    "named@fake-mb.com.tr")
            RESEARCH.enqueue(c)
            evidence={"domain_resolution_attempts":[
                {"reason":"country_missing","source_fetches":0},
                {"reason":"official_company_domain_unverified","source_fetches":0},
                {"reason":"official_company_domain_unverified",
                 "source_evidence":[
                    {"url":"https://fake-mb.com.tr/",
                     "error_code":"evidence_dns_resolved_non_public_address"}]}]}
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human',
                    last_error='official_company_domain_unverified',
                    attempts=4,result_json=? WHERE customer_id=?""",
                    (json.dumps(evidence),cid))
            import services as SV
            job=c.execute("""SELECT id FROM crm_intake_research_jobs
                  WHERE customer_id=?""",(cid,)).fetchone()["id"]
            SV.log_change(c,"crm_intake_research_jobs",job,
                "card_direct_site_research_retry",
                "poisoned_search","direct_site_failed",actor="test")
            c.commit()
            self.assertEqual(RESEARCH.requeue_card_fakeip_doh_once(c),[cid])
            self.assertEqual(RESEARCH.requeue_card_fakeip_doh_once(c),[])
            r=c.execute("""SELECT status,attempts,last_error FROM
                    crm_intake_research_jobs WHERE customer_id=?""",
                    (cid,)).fetchone()
            self.assertEqual(tuple(r),
                ("retry",4,RESEARCH.CARD_FAKEIP_DOH_RECOVERY_VERSION))
            self.assertEqual(tuple(c.execute(
                "SELECT country,tz,domain FROM customers WHERE id=?",
                (cid,)).fetchone()),(None,None,None))
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox"
                ).fetchone()[0],0)

    def test_domain_search_diagnostics_are_saved_without_unholding_or_outreach(self):
        cid=self.create(domain=None)
        fake={
            "ok":False,"reason":"official_company_domain_unverified",
            "resolver_status":"unresolved",
            "diagnostics":{
                "queries":["Fake MB Ltd India","Fake MB Ltd official website"],
                "search_calls":2,"search_results_seen":8,
                "unique_candidate_sites":4,"site_checks":2,"site_check_cap":2,
                "source_fetches":1,"source_fetch_cap":2,
                "source_evidence":[{"url":"https://expo.example/member?id=secret",
                    "decision":"source_identity_matched","fetch_attempted":True,
                    "candidate_count":1,"name_ratio":1.0}],
                "candidate_checks":[{"url":"https://wrong.example/",
                    "decision":"homepage_identity_mismatch","score":2,
                    "homepage_match":False,"website_pages_checked":1}],
                "rejected":[{"url":"https://directory.example/",
                    "reason":"non_official_or_platform"}],
            },
        }
        with patch.object(RESEARCH,"resolve_missing_domain",return_value=fake):
            out=RESEARCH.run_once()
        self.assertEqual(out["action"],"retry")
        self.assertEqual(out["domain_resolution"]["search_calls"],2)
        with self.conn() as c:
            job=c.execute("SELECT * FROM crm_intake_research_jobs WHERE customer_id=?",(cid,)).fetchone()
            audit=json.loads(job["result_json"])
            self.assertEqual(len(audit["domain_resolution_attempts"]),1)
            self.assertEqual(audit["domain_resolution_attempts"][0]["unique_candidate_sites"],4)
            self.assertEqual(audit["domain_resolution_attempts"][0]["version"],
                             RESEARCH.DOMAIN_SEARCH_VERSION)
            self.assertEqual(audit["domain_resolution_attempts"][0]["source_fetches"],1)
            self.assertEqual(audit["domain_resolution_attempts"][0]["source_evidence"][0]["url"],
                             "https://expo.example/member")
            self.assertEqual(audit["domain_resolution_attempts"][0]["candidate_checks"][0]["decision"],
                             "homepage_identity_mismatch")
            customer=c.execute("SELECT excluded,status,domain FROM customers WHERE id=?",(cid,)).fetchone()
            self.assertEqual(tuple(customer),(1,"待背调",None))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)

    def test_country_missing_requeues_only_after_country_is_corrected(self):
        cid=self.create(domain=None,country=None)
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            job=c.execute("SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",(cid,)).fetchone()
            c.execute("""UPDATE crm_intake_research_jobs
                         SET status='needs_human',attempts=1,last_error='country_missing',
                             updated_at='2000-01-01 00:00:00'
                         WHERE id=?""",(job["id"],))
            c.commit()
            c.execute("UPDATE customers SET country='India' WHERE id=?",(cid,))
            import services as SV
            SV.log_change(c,"customers",cid,"country",None,"India",
                          reason="synthetic corrected intake",actor="test")
            c.commit()
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[cid])
            again=c.execute("SELECT status,attempts FROM crm_intake_research_jobs WHERE id=?",
                            (job["id"],)).fetchone()
            self.assertEqual(tuple(again),("retry",1))
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])

    def test_resolve_missing_domain_passes_persisted_source_evidence_to_resolver(self):
        source_url="https://expo.example/exhibitors/fake-mb"
        cid=self.create(domain=None,evidence_urls=[source_url])
        captured={}
        def resolver(identity,*,country):
            captured["identity"]=identity
            captured["country"]=country
            return {"status":"unresolved","diagnostics":{"source_fetches":1}}
        with self.conn() as c:
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
            result=RESEARCH.resolve_missing_domain(c,customer,resolver=resolver)
        self.assertEqual(result["reason"],"official_company_domain_unverified")
        self.assertEqual(captured["country"],"印度")
        self.assertEqual(captured["identity"]["evidence_urls"],[source_url])

    def test_new_external_evidence_requeues_one_bounded_attempt_and_preserves_hold(self):
        cid=self.create(domain=None)
        source_url="https://association.example/members/fake-mb"
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            job=c.execute("SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                           (cid,)).fetchone()
            c.execute("""UPDATE crm_intake_research_jobs
                         SET status='needs_human',attempts=3,
                             last_error='official_company_domain_unverified',
                             updated_at='2000-01-01 00:00:00'
                         WHERE id=?""",(job["id"],))
            c.commit()
            values=INTAKE.cleaned(INTAKE.Lead(
                company_name="Fake MB Ltd",country="India",
                evidence_urls=[source_url]))
            submitted=INTAKE.submit(
                c,values,owner="usr_alex",source="external_agent",
                token_id=None,idempotency="new-source-evidence",
                direct=True,
            )
            self.assertEqual(submitted["status"],"existing")
            self.assertEqual(submitted["evidence_added"],1)
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[cid])
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            row=c.execute("SELECT status,attempts,last_error FROM crm_intake_research_jobs "
                          "WHERE id=?",(job["id"],)).fetchone()
            self.assertEqual(tuple(row),("retry",3,"new_intake_input_retry"))
            self.assertEqual(c.execute("""SELECT COUNT(*) FROM change_log
                WHERE entity='crm_intake_research_jobs' AND entity_id=?
                  AND field='source_evidence_recovery'""",(job["id"],)).fetchone()[0],1)
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
            self.assertEqual(customer["excluded"],1)
            self.assertEqual(customer["status"],"待背调")
            self.assertEqual(customer["exclude_reason"],INTAKE.HOLD)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            captured={}
            def resolver(identity,*,country):
                captured["evidence_urls"]=identity["evidence_urls"]
                return {"status":"unresolved","diagnostics":{}}
            RESEARCH.resolve_missing_domain(c,customer,resolver=resolver)
            self.assertEqual(captured["evidence_urls"],[source_url])
            # Repeating the same idempotent Agent submission adds no new evidence.
            repeated=INTAKE.submit(
                c,values,owner="usr_alex",source="external_agent",
                token_id=None,idempotency="new-source-evidence",
                direct=True,
            )
            self.assertEqual(repeated["evidence_added"],0)
            second_url="https://expo.example/fake-mb/profile"
            second_values=INTAKE.cleaned(INTAKE.Lead(
                company_name="Fake MB Ltd",country="India",
                evidence_urls=[second_url]))
            repeated_with_new=INTAKE.submit(
                c,second_values,owner="usr_alex",source="external_agent",
                token_id=None,idempotency="new-source-evidence",
                direct=True,
            )
            self.assertEqual(repeated_with_new["evidence_added"],1)
            canonical=c.execute("""SELECT evidence_json FROM crm_customer_intake
                WHERE customer_id=? AND status='created_hold'""",(cid,)).fetchone()
            self.assertEqual(json.loads(canonical["evidence_json"]),[source_url,second_url])
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])

    def test_evidence_arriving_during_running_domain_check_is_not_lost(self):
        cid=self.create(domain=None)
        source_url="https://expo.example/members/fake-mb"
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            job=c.execute("SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                          (cid,)).fetchone()
            c.execute("""UPDATE crm_intake_research_jobs
                         SET status='running',attempts=1,updated_at='2000-01-01 00:00:00'
                         WHERE id=?""",(job["id"],))
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",job["id"],
                "domain_resolution_started",None,"2000-01-01 00:00:00",
                reason="synthetic run-start marker",actor="test")
            c.execute("""UPDATE change_log SET changed_at='2000-01-01 00:00:00'
                         WHERE entity='crm_intake_research_jobs' AND entity_id=?
                           AND field='domain_resolution_started'""",(job["id"],))
            c.commit()
            values=INTAKE.cleaned(INTAKE.Lead(
                company_name="Fake MB Ltd",country="India",
                evidence_urls=[source_url]))
            added=INTAKE.submit(
                c,values,owner="usr_alex",source="external_agent",
                token_id=None,idempotency="evidence-during-run",direct=True)
            self.assertEqual(added["evidence_added"],1)
            # The current run finishes after the evidence arrived. Its updated_at
            # is newer than the evidence change, but the run-start marker is not.
            c.execute("""UPDATE crm_intake_research_jobs
                         SET status='needs_human',last_error='official_company_domain_unverified',
                             updated_at='2099-01-01 00:00:00'
                         WHERE id=?""",(job["id"],))
            c.commit()
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[cid])
            self.assertEqual(RESEARCH.requeue_corrected_intake_inputs(c),[])
            final=c.execute("SELECT status,attempts FROM crm_intake_research_jobs WHERE id=?",
                            (job["id"],)).fetchone()
            self.assertEqual(tuple(final),("retry",1))

    def test_worker_records_domain_resolution_start_before_external_research(self):
        cid=self.create(domain=None)
        def fake_resolver(conn,customer):
            conn.execute("UPDATE customers SET domain='fake-mb.example' WHERE id=?",
                         (customer["id"],))
            return {"ok":True,"domain":"fake-mb.example","changed":True,
                    "diagnostics":{"source_fetches":0}}
        with patch.object(RESEARCH,"resolve_missing_domain",side_effect=fake_resolver):
            result=RESEARCH.run_once(research_fn=self.fake_research)
        self.assertEqual(result["action"],"researched")
        with self.conn() as c:
            job=c.execute("SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                          (cid,)).fetchone()
            self.assertEqual(c.execute("""SELECT COUNT(*) FROM change_log
                WHERE entity='crm_intake_research_jobs' AND entity_id=?
                  AND field='domain_resolution_started'""",(job["id"],)).fetchone()[0],1)

    def test_backfills_existing_held_customer_then_writes_research_only(self):
        cid=self.create()
        report=RESEARCH.run_once(research_fn=self.fake_research)
        self.assertEqual(report["action"],"researched")
        self.assertEqual(report["customer_id"],cid)
        self.assertEqual(report["enqueued"],1)
        with self.conn() as c:
            customer=c.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
            self.assertEqual(customer["excluded"],1)
            self.assertEqual(customer["status"],"待背调")
            self.assertEqual(customer["exclude_reason"],INTAKE.HOLD)
            self.assertIn("https://fake-mb.example/contact",customer["profile_md"])
            self.assertIn(RESEARCH.REPORT_MARKER,customer["profile_md"])
            contacts=c.execute("SELECT * FROM contacts WHERE customer_id=?",(cid,)).fetchall()
            self.assertEqual(len(contacts),1)
            self.assertEqual(contacts[0]["is_do_not_send"],0)
            self.assertEqual(contacts[0]["verify_result"],"待核验")
            job=c.execute("SELECT * FROM crm_intake_research_jobs").fetchone()
            self.assertEqual(job["status"],"done")
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0],0)
            # No duplicate research on next scheduler tick.
        idle=RESEARCH.run_once(research_fn=lambda *_:self.fail("duplicate research"))
        self.assertEqual(idle["action"],"idle")

    def test_existing_approval_missing_geo_is_researched_before_old_retries(self):
        """Actual ordering: awaiting review with missing location > old retries.

        Country and timezone remain unknown until independent source proof;
        prioritization is not permission to guess the country or send email.
        """
        import datetime as dt
        old=self.create(domain="https://fake-mb.example",country="India")
        with self.conn() as c:
            new_values=INTAKE.cleaned(INTAKE.Lead(
                company_name="Independent Synthetic Applicant Ltd",
                website="https://fresh-applicant.example",country=""))
            new=INTAKE.submit(c,new_values,owner="usr_alex",
                              source="manual_quick",direct=True)["customer_id"]
            self.assertNotEqual(old,new)
            RESEARCH.enqueue(c)
            stamp=(RESEARCH._now()-dt.timedelta(hours=4)).strftime(
                "%Y-%m-%d %H:%M:%S")
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='retry',due_at=?,attempts=2
                   WHERE customer_id=?""",(stamp,old))
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='pending',due_at=?
                   WHERE customer_id=?""",(db.now_str(),new))
            c.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,status,approval_status,to_addr,subject,
                     body_text,created_at,updated_at)
                   VALUES('EML-GEO-NEEDS-VERIFY',?,'awaiting_approval',
                          'awaiting_approval','buyer@fresh-applicant.example',
                          'Synthetic draft','Synthetic body',?,?)""",
                (new,db.now_str(),db.now_str()))
            c.commit()
        # The site fetch may produce no evidence. That is allowed: the test
        # asserts only that the research worker selected the right business
        # need, never a made-up company address/timezone.
        RESEARCH.run_once(research_fn=self.fake_research)
        with self.conn() as c:
            old_job=c.execute(
                "SELECT attempts FROM crm_intake_research_jobs WHERE customer_id=?",
                (old,)).fetchone()
            new_job=c.execute(
                "SELECT attempts FROM crm_intake_research_jobs WHERE customer_id=?",
                (new,)).fetchone()
            self.assertEqual(old_job["attempts"],2)
            self.assertEqual(new_job["attempts"],1)
            customer=c.execute(
                "SELECT country,tz FROM customers WHERE id=?",(new,)
            ).fetchone()
            self.assertEqual(customer["country"] or "","")
            self.assertEqual(customer["tz"] or "","")

    def test_hard_hold_does_not_enable_generic_research(self):
        cid=self.create()
        with self.conn() as c:
            denied=CONTACT.research_customer_contacts(
                c,cid,research_fn=lambda *_:self.fail("unexpected fetch"))
            self.assertEqual(denied["reason"],"customer_excluded")
            c.execute("UPDATE customers SET exclude_reason='owner_suppression' WHERE id=?",(cid,))
            c.commit()
        result=RESEARCH.run_once(research_fn=lambda *_:self.fail("must not fetch"))
        self.assertEqual(result["action"],"idle")  # never enqueued

    def test_intake_403_triggers_single_official_www_variant(self):
        cid=self.create()
        visited=[]
        def alternative(site,products):
            visited.append(site)
            if site=="fake-mb.example":
                return {
                    "website":"https://fake-mb.example",
                    "pages":[], "contacts":[], "matches":[],
                    "contact_research_status":"needs_manual_review",
                    "company_type":None,"application_keywords":[],
                    "errors":[{"url":"https://fake-mb.example/",
                               "error":"403 Forbidden"}],
                }
            if site=="www.fake-mb.example":
                return {
                    "website":"https://www.fake-mb.example",
                    "pages":[{"url":"https://www.fake-mb.example/contact",
                              "text":"Official Fake MB Ltd manufacturer of "
                                     "UV additive masterbatch for plastic film"}],
                    "contacts":[],"matches":[],
                    "contact_research_status":"no_contact_found",
                    "company_type":"masterbatch",
                    "application_keywords":["masterbatch","film"],
                    "errors":[],
                }
            self.fail("third party or unbounded site: "+site)
        result=RESEARCH.run_once(research_fn=alternative)
        self.assertEqual(result["action"],"researched")
        self.assertEqual(visited,["fake-mb.example","www.fake-mb.example"])
        with self.conn() as c:
            stored=c.execute(
                "SELECT status,result_json FROM crm_intake_research_jobs "
                "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(stored["status"],"done")
            self.assertIn("www.fake-mb.example",stored["result_json"])
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_old_403_failure_requeues_once_with_audit_never_releases_customer(self):
        cid=self.create()
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human', attempts=3,
                    last_error='needs_manual_review:403 Forbidden'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_403_www_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_official_403_www_recovery(c),[])
            c.commit()
            j=c.execute("SELECT status,attempts FROM crm_intake_research_jobs "
                        "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(j),("retry",3))
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human', attempts=4,
                    last_error='needs_manual_review:403 Forbidden'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_403_www_recovery(c),[])
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE entity='crm_intake_research_jobs' "
                "AND field='official_www_403_recovery'").fetchone()[0],1)
            self.assertEqual(RESEARCH.requeue_official_sitemap_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_official_sitemap_recovery(c),[])
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human',attempts=5,
                    last_error='403 Forbidden' WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_sitemap_recovery(c),[])
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",
                                       (cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE entity='crm_intake_research_jobs' "
                "AND field='official_sitemap_403_recovery'").fetchone()[0],1)

    def test_appended_official_links_are_passed_to_domain_resolver_as_hints(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            c.execute(
                """INSERT INTO crm_customer_intake
                   (id,owner_user_id,source,request_key,name,country,
                    evidence_json,status,customer_id,created_at,updated_at)
                   VALUES('INT-LATER-SITE','usr_alex','external_agent_enrichment',
                     'synthetic-late-site','Fake MB Ltd','Vietnam',
                     '["https://verified-source.example/about",
                       "https://trade-directory.example/profile"]',
                     'research_appended',?,?,?)""",
                (cid,db.now_str(),db.now_str()))
            row=dict(c.execute(
                "SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
            captured=[]
            def fake_resolver(identity,*,country):
                captured.append((identity,country))
                return {"ok":False,"reason":"not_confirmed"}
            response=RESEARCH.resolve_missing_domain(
                c,row,resolver=fake_resolver)
            self.assertEqual(response["reason"],"official_company_domain_unverified")
            self.assertEqual(len(captured),1)
            self.assertIn("https://verified-source.example/about",
                          captured[0][0]["evidence_urls"])
            self.assertIn(captured[0][1],("Vietnam","越南"))
            self.assertEqual(c.execute(
                "SELECT domain FROM customers WHERE id=?",(cid,)).fetchone()[0],None)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_new_external_source_immediately_reopens_14_day_deferred_research(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='auto_deferred',attempts=4,
                       last_error='official_company_domain_unverified',
                       due_at='2099-01-01 00:00:00',
                       updated_at='2000-01-01 00:00:00'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_customer_intake
                   (id,owner_user_id,source,request_key,name,country,
                    evidence_json,status,customer_id,created_at,updated_at)
                   VALUES('INT-EVIDENCE-A','usr_alex','external_agent_enrichment',
                     'synthetic-external-evidence','Fake MB Ltd','Vietnam',
                     '["https://fake-mb.example/contact"]',
                     'research_appended',?,?,?)""",
                (cid,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_late_enrichment_evidence(c),[cid])
            self.assertEqual(RESEARCH.requeue_late_enrichment_evidence(c),[])
            j=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(tuple(j),("retry",4,"fresh_external_source_evidence"))
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_sector_gap_requeues_one_first_party_product_crawl_without_outreach(self):
        cid=self.create(domain="https://fake-mb.example",country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=6,result_json=? WHERE customer_id=?""",
                (json.dumps({
                    "official_evidence":5,
                    "official_findings":[{
                        "site":"fake-mb.example",
                        "company_type":None,"product_matches":[],
                        "application_keywords":[],"pages_read":5
                    }]
                }),cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',1,?,
                     'company_category_not_established',?)""",
                (cid,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_sector_evidence_gap(c),[cid])
            self.assertEqual(RESEARCH.requeue_official_sector_evidence_gap(c),[])
            j=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs "
                "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(j),(
                "retry",6,"official_sector_catalogue_retry"))
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM change_log WHERE "
                "field='official_sector_catalogue_recovery'"
            ).fetchone()[0],1)

    def test_sector_gap_cannot_requeue_after_proven_product_match_or_with_draft(self):
        cid=self.create(domain="https://fake-mb.example")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=6,result_json=? WHERE customer_id=?""",
                (json.dumps({
                    "official_evidence":3,
                    "official_findings":[{
                        "site":"fake-mb.example",
                        "company_type":None,"product_matches":[{
                            "product_code":"AO-1010","match_type":"strong",
                            "evidence":[{
                                "source_url":"https://fake-mb.example/products/"
                            }]}],
                        "application_keywords":[]
                    }]
                }),cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',1,?,
                      'company_category_not_established',?)""",
                (cid,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_sector_evidence_gap(c),[])
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_saved_worker_search_candidate_is_reused_only_as_unverified_navigation_hint(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET result_json=?
                   WHERE customer_id=?""",
                (json.dumps({"domain_resolution_attempts":[{
                    "rejected":[
                        {"url":"https://blk.vn/",
                         "reason":"weak_search_identity_match"},
                        {"url":"https://directory.example/",
                         "reason":"non_official_or_platform"},
                    ]}]}),cid))
            c.commit()
            customer=dict(c.execute("SELECT * FROM customers WHERE id=?",
                                    (cid,)).fetchone())
            seen=[]
            def fake_resolver(identity,*,country):
                seen.append(identity)
                return {"status":"unresolved",
                        "diagnostics":{"rejected":[]}}
            result=RESEARCH.resolve_missing_domain(
                c,customer,resolver=fake_resolver)
            self.assertFalse(result["ok"])
            self.assertEqual(
                seen[0]["prior_weak_search_candidate_urls"],
                ["https://blk.vn/"])
            self.assertIsNone(c.execute(
                "SELECT domain FROM customers WHERE id=?",(cid,)
            ).fetchone()[0])
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_localized_domain_recovery_failure_never_becomes_manual_sender_gate(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs SET status='running',
                       attempts=6,last_error='intake_localized_name_retry'
                       WHERE customer_id=?""",(cid,))
            job=dict(c.execute(
                "SELECT * FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone())
            result=RESEARCH._mark_failure(
                c,job,"official_company_domain_unverified",
                current=RESEARCH._now())
            self.assertEqual(result,"auto_deferred")
            self.assertEqual(c.execute(
                "SELECT status FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()[0],"auto_deferred")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_localized_weak_search_candidate_requeues_once_without_promoting_lead(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            result={"domain_resolution_attempts":[{
                "version":"intake_official_domain_from_company_name_v3",
                "status":"unresolved","reason":"official_company_domain_unverified",
                "rejected":[
                    {"url":"https://blk.vn/","reason":"weak_search_identity_match"},
                    {"url":"https://directory.example/list","reason":"non_official_or_platform"}
                ]}]}
            c.execute(
                """UPDATE crm_intake_research_jobs SET
                   status='auto_deferred',attempts=5,
                   last_error='official_company_domain_unverified',
                   due_at='2099-01-01 00:00:00',result_json=?
                   WHERE customer_id=?""",
                (json.dumps(result),cid))
            c.commit()
            self.assertEqual(RESEARCH.requeue_localized_weak_domain_candidate(c),[cid])
            self.assertEqual(RESEARCH.requeue_localized_weak_domain_candidate(c),[])
            j=c.execute(
                """SELECT status,attempts,last_error FROM crm_intake_research_jobs
                   WHERE customer_id=?""",(cid,)).fetchone()
            self.assertEqual(tuple(j),(
                "retry",5,"intake_localized_name_retry"))
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE field='localized_weak_candidate_identity_recovery'
                     AND entity_id=(SELECT id FROM crm_intake_research_jobs
                                    WHERE customer_id=?)""",(cid,)
            ).fetchone()[0],1)
            customer=c.execute(
                "SELECT domain,status,excluded FROM customers WHERE id=?",
                (cid,)).fetchone()
            self.assertIsNone(customer["domain"])
            self.assertEqual(customer["status"],"待背调")
            self.assertEqual(customer["excluded"],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_only_actual_weak_first_party_candidates_qualify_for_localized_recheck(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET
                   status='auto_deferred',attempts=5,
                   last_error='official_company_domain_unverified',
                   due_at='2099-01-01 00:00:00',
                   result_json='{"domain_resolution_attempts":[
                      {"rejected":[
                        {"url":"https://directory.example/list",
                         "reason":"non_official_or_platform"}]}]}'
                   WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_localized_weak_domain_candidate(c),[])
            self.assertEqual(c.execute(
                "SELECT status FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()[0],"auto_deferred")
    def test_old_14_day_delay_shortens_and_final_exhaustion_is_bounded(self):
        cid=self.create(domain=None,country="Vietnam")
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='auto_deferred',
                   attempts=4,last_error='official_company_domain_unverified',
                   due_at='2099-01-01 00:00:00'
                   WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(c),[cid])
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(c),[])
            c.execute("""UPDATE crm_intake_research_jobs
                         SET status='auto_deferred',
                             last_error='official_company_domain_unverified',
                             due_at='2000-01-01 00:00:00'
                         WHERE customer_id=?""",(cid,))
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(c),[cid])
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(c),[])
            c.execute("""UPDATE crm_intake_research_jobs
                   SET status='running',attempts=6
                   WHERE customer_id=?""",(cid,))
            j=dict(c.execute(
                "SELECT * FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone())
            outcome=RESEARCH._mark_failure(
                c,j,"official_company_domain_unverified",current=RESEARCH._now())
            self.assertEqual(outcome,"evidence_exhausted")
            self.assertEqual(c.execute(
                "SELECT status FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()[0],"evidence_exhausted")
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(c),[])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_old_30_day_contact_delay_rechecks_now_but_never_approves(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',attempts=6,
                   result_json='{"official_evidence":4}'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                     'official_contact_missing_or_suppressed',
                     '2099-01-01 00:00:00',?)""",(cid,db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_automatic_contact_refresh(c),[cid])
            self.assertEqual(RESEARCH.requeue_automatic_contact_refresh(c),[])
            j=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(tuple(j),("retry",6,"periodic_official_contact_refresh"))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)

    def test_exhausted_missing_domain_uses_distinct_strategy_and_deferred_refresh(self):
        import datetime as dt
        import prospect_source_identity_resolver as RES
        cid=self.create(domain=None,country="Vietnam")
        queries=RESEARCH._alternate_official_domain_queries(
            "BAIKSAN VIETNAM CO LTD NO 50 ROAD 3","Vietnam")
        self.assertIn("BAIKSAN VIETNAM",queries[0])
        self.assertNotIn("ROAD",queries[0])
        self.assertEqual(len(queries),3)
        for platform in ("https://panjiva.com/client",
                         "https://en.nbd.ltd/company",
                         "https://www.vietnamexportdata.com/"):
            self.assertFalse(RES._candidate_url_ok(platform,"","Candidate"))
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs SET
                 status='needs_human',attempts=3,
                 last_error='official_company_domain_unverified'
                 WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_alternate_domain_search(c),[cid])
            self.assertEqual(RESEARCH.requeue_alternate_domain_search(c),[])
            original=c.execute(
                "SELECT * FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(original["attempts"],3)
            self.assertEqual(original["last_error"],"intake_domain_alias_retry")
            c.execute("""UPDATE crm_intake_research_jobs
                         SET status='running',attempts=4 WHERE customer_id=?""",
                      (cid,))
            job=dict(c.execute(
                "SELECT * FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone())
            time=RESEARCH._now()
            self.assertEqual(RESEARCH._mark_failure(
                c,job,"official_company_domain_unverified",current=time),
                "auto_deferred")
            c.commit()
            saved=c.execute(
                "SELECT status,due_at,attempts FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(saved["status"],"auto_deferred")
            self.assertEqual(saved["attempts"],4)
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(
                c,current=time),[])
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(
                c,current=time+dt.timedelta(days=15)),[cid])
            self.assertEqual(RESEARCH.requeue_periodic_domain_refresh(
                c,current=time+dt.timedelta(days=15)),[])
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)

    def test_exhausted_official_contact_without_email_gets_distinct_sitemap_lane(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs SET status='done',
                  attempts=3,result_json='{"official_evidence":4}'
                  WHERE customer_id=?""",(cid,))
            c.execute("""INSERT INTO crm_intake_trial_jobs
                  (customer_id,stage,last_error,next_attempt_at,updated_at)
                  VALUES(?,'auto_deferred_no_contact',
                         'official_contact_missing_or_suppressed',
                         '2099-01-01 00:00:00',?)""",(cid,db.now_str()))
            c.commit()
            self.assertEqual(
                RESEARCH.requeue_exhausted_official_gateway_discovery(c),[cid])
            self.assertEqual(
                RESEARCH.requeue_exhausted_official_gateway_discovery(c),[])
            row=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(tuple(row),(
                "retry",3,"intake_gateway_sitemap_retry"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
    def test_live_recovery_uses_fresh_due_cutoff_not_stale_captured_second(self):
        import datetime as dt
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='pending',
                   due_at=? WHERE customer_id=?""",(db.now_str(),cid))
            c.commit()
        earlier=RESEARCH._now()-dt.timedelta(seconds=15)
        # An explicit replay clock cannot claim a task from the future.
        replay=RESEARCH.run_once(current=earlier,research_fn=self.fake_research)
        self.assertEqual(replay["action"],"idle")
        # The autonomous worker's captured clock can lag actual recovery
        # timestamps; its due query must use a refreshed live cutoff.
        with patch.object(RESEARCH,"_now",return_value=earlier):
            result=RESEARCH.run_once(research_fn=self.fake_research)
        self.assertEqual(result["action"],"researched")
        self.assertEqual(result["customer_id"],cid)
        with self.conn() as c:
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_browser_startup_timeout_rescues_once_without_verifying_agent_email(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=10,result_json=? WHERE customer_id=?""",
                (json.dumps({
                    "official_evidence":8,
                    "imported_mailbox_attempts":[{
                        "rendered_browser_errors":[{
                          "url":"https://fake-mb.example/en/",
                          "error":"TimeoutError:isolated Chromium startup timeout"
                        }]
                    }]
                }),cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                    'official_contact_missing_or_suppressed',
                    '2099-01-01 00:00:00',?)""",
                (cid,db.now_str()))
            jid=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()["id"]
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",jid,
                "official_fakeip_dns_recovery",
                "fake_ip","doh_checked",reason="synthetic test",actor="test")
            c.commit()
            self.assertEqual(RESEARCH.requeue_browser_startup_timeout_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_browser_startup_timeout_recovery(c),[])
            j=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE id=?",
                (jid,)).fetchone()
            self.assertEqual(tuple(j),(
                "retry",10,"official_chromium_coldstart_retry"))
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_fake_ip_dns_failure_gets_one_safe_browser_retry(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=9,result_json=?
                   WHERE customer_id=?""",
                (json.dumps({
                    "official_evidence":8,
                    "imported_mailbox_attempts":[{
                        "site":"https://fake-mb.example/en/about.html",
                        "rendered_browser_errors":[{
                            "error":"ValueError:official browser target has non-public DNS address"
                        }]
                    }]
                }),cid))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                     'official_contact_missing_or_suppressed',
                     '2099-01-01 00:00:00',?)""",
                (cid,db.now_str()))
            jid=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()["id"]
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",jid,
                "official_rendered_footer_recovery",
                "static_html","browser_started",
                reason="synthetic prior browser strategy",
                actor="lanjing_intake_research_worker")
            c.commit()
            self.assertEqual(RESEARCH.requeue_fake_ip_render_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_fake_ip_render_recovery(c),[])
            r=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE id=?",
                (jid,)).fetchone()
            self.assertEqual(tuple(r),("retry",9,"official_fakeip_doh_retry"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)

    def test_rendered_locale_browser_recovery_is_one_bounded_follow_up(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=8,
                   result_json='{"official_evidence":4,"official_findings":[
                    {"site":"https://fake-mb.example/en/company/about-us.html"}]}'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                       'official_contact_missing_or_suppressed',
                       '2099-01-01 00:00:00',?)""",(cid,db.now_str()))
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,source,
                   verify_note,verify_result,is_do_not_send)
                   VALUES('CON-SYN-RENDERED',?,'info@fake-mb.example',
                     'External Agent API:official',
                     'external_agent_unverified_needs_research','待核验',0)""",
                (cid,))
            job=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()["id"]
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",job,
                "official_locale_homepage_recovery",
                "missing","previous_static_attempt",
                reason="synthetic locale test",actor="test")
            c.commit()
            self.assertEqual(RESEARCH.requeue_rendered_locale_footer_gap(c),[cid])
            self.assertEqual(RESEARCH.requeue_rendered_locale_footer_gap(c),[])
            r=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs WHERE id=?",
                (job,)).fetchone()
            self.assertEqual(tuple(r),("retry",8,"official_rendered_footer_retry"))
            self.assertEqual(c.execute(
                """SELECT count(*) FROM change_log
                   WHERE field='official_rendered_footer_recovery'"""
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT verify_result FROM contacts WHERE id='CON-SYN-RENDERED'"
            ).fetchone()[0],"待核验")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_localized_homepage_navigation_recovery_is_one_time_and_preserves_holds(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=7,
                   result_json='{"official_evidence":4,"official_findings":[
                       {"site":"https://fake-mb.example/en/company/about-us.html",
                        "pages_read":5}]}'
                   WHERE customer_id=?""",
                (cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                    customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                     'official_contact_missing_or_suppressed',
                     '2099-01-01 00:00:00',?)""",
                (cid,db.now_str()))
            c.execute(
                """INSERT INTO contacts(
                    id,customer_id,email,source,verify_note,
                    verify_result,is_do_not_send)
                   VALUES('CON-LOC-HINT',?,'info@fake-mb.example',
                     'External Agent API:official',
                     'external_agent_unverified_needs_research','待核验',0)""",
                (cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_locale_footer_contact_gap(c),[cid])
            self.assertEqual(RESEARCH.requeue_locale_footer_contact_gap(c),[])
            job=c.execute(
                """SELECT status,attempts,last_error
                   FROM crm_intake_research_jobs WHERE customer_id=?""",
                (cid,)).fetchone()
            self.assertEqual(tuple(job),
                             ("retry",7,"official_locale_homepage_retry"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM change_log WHERE field='official_locale_homepage_recovery'"
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT source,verify_result FROM contacts WHERE id='CON-LOC-HINT'"
            ).fetchone()["source"],"External Agent API:official")
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_no_localized_site_does_not_repeat_crawl_on_imported_mailbox(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',
                   attempts=7,
                   result_json='{"official_evidence":4,"official_findings":[
                       {"site":"https://fake-mb.example/products.html"}]}'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,last_error,next_attempt_at,updated_at)
                   VALUES(?,'auto_deferred_no_contact',
                     'official_contact_missing_or_suppressed',
                     '2099-01-01 00:00:00',?)""",(cid,db.now_str()))
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,source,
                   verify_note,verify_result,is_do_not_send)
                   VALUES('CON-LOC-NOPE',?,'info@fake-mb.example',
                    'External Agent API:official',
                    'external_agent_unverified_needs_research','待核验',0)""",
                (cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_locale_footer_contact_gap(c),[])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_imported_third_party_mailbox_triggers_one_immediate_official_recrawl(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='done',attempts=3,
                       result_json='{"official_evidence":5}'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,last_error,updated_at)
                   VALUES(?,'auto_deferred_no_contact','2099-01-01 00:00:00',
                       'official_contact_missing_or_suppressed',?)""",
                (cid,db.now_str()))
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,source,verify_note,
                   verify_result,is_do_not_send)
                   VALUES('CON-FAKE-HINT',?,'info@fake-mb.example',
                   'External Agent API:third_party',
                   'external_agent_unverified_needs_research','待核验',1)""",
                (cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_imported_mailbox_evidence(c),[cid])
            self.assertEqual(RESEARCH.requeue_imported_mailbox_evidence(c),[])
            job=c.execute(
                """SELECT status,attempts,last_error FROM crm_intake_research_jobs
                   WHERE customer_id=?""",(cid,)).fetchone()
            self.assertEqual(tuple(job),(
                "retry",3,"imported_mailbox_official_confirmation"))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='crm_intake_research_jobs'
                     AND field='imported_mailbox_evidence_recovery'"""
            ).fetchone()[0],1)

    def test_sitemap_strategy_is_one_time_and_keeps_original_attempt_count(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            job=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',attempts=4,
                   result_json='{"official_evidence":6}' WHERE customer_id=?""",
                (cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,last_error,updated_at)
                   VALUES(?,'auto_deferred_no_contact','2099-01-01 00:00:00',
                    'official_contact_missing_or_suppressed',?)""",
                (cid,db.now_str()))
            c.execute(
                """INSERT INTO contacts(id,customer_id,email,source,verify_note,
                   verify_result,is_do_not_send)
                   VALUES('CON-SITEMAP-HINT',?,'info@fake-mb.example',
                   'External Agent API:third_party',
                   'external_agent_unverified_needs_research','待核验',1)""",
                (cid,))
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",job["id"],
                "imported_mailbox_evidence_recovery","missing","prior_finished",
                reason="synthetic first strategy",actor="lanjing_intake_research_worker")
            c.commit()
            self.assertEqual(RESEARCH.requeue_imported_mailbox_sitemap_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_imported_mailbox_sitemap_recovery(c),[])
            c.commit()
            row=c.execute(
                """SELECT status,attempts,last_error FROM crm_intake_research_jobs
                   WHERE customer_id=?""",(cid,)).fetchone()
            self.assertEqual(tuple(row),(
                "retry",4,"imported_mailbox_sitemap_source_verification"))
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_monthly_official_recheck_is_due_only_and_preserves_safety(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='done',attempts=3,
                       result_json='{"official_evidence":4}'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,updated_at,last_error)
                   VALUES(?,'auto_deferred_no_contact','2000-01-01 00:00:00',?,
                     'official_contact_missing_or_suppressed')""",
                (cid,db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_automatic_contact_refresh(c),[cid])
            self.assertEqual(RESEARCH.requeue_automatic_contact_refresh(c),[])
            c.commit()
            research=c.execute(
                "SELECT status,attempts FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(tuple(research),("retry",3))
            trial=c.execute(
                "SELECT stage,next_attempt_at FROM crm_intake_trial_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            self.assertEqual(trial["stage"],"contact_research_pending")
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='crm_intake_research_jobs'
                     AND field='periodic_official_contact_refresh'"""
            ).fetchone()[0],1)

    def test_five_page_recovery_after_two_evidence_only_misses_is_bounded(self):
        cid=self.create()
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            row=c.execute(
                "SELECT id FROM crm_intake_research_jobs WHERE customer_id=?",
                (cid,)).fetchone()
            c.execute(
                """UPDATE crm_intake_research_jobs
                   SET status='done',attempts=2,
                       result_json='{"official_evidence":3}'
                   WHERE id=?""",(row["id"],))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',?,
                       'official_contact_missing_or_suppressed',?)""",
                (cid,db.now_str(),db.now_str()))
            import services as SV
            SV.log_change(
                c,"crm_intake_research_jobs",row["id"],
                "official_gateway_navigation_recovery","old","used",
                reason="synthetic first retry exhausted",actor="test")
            c.commit()
            self.assertEqual(
                RESEARCH.requeue_official_deep_navigation_after_gateway_gap(c),[cid])
            self.assertEqual(
                RESEARCH.requeue_official_deep_navigation_after_gateway_gap(c),[])
            c.commit()
            stage=c.execute(
                """SELECT status,attempts,last_error
                   FROM crm_intake_research_jobs WHERE id=?""",
                (row["id"],)).fetchone()
            self.assertEqual(tuple(stage),(
                "retry",2,"official_deep_navigation_retry_v1"))
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_intake_worker_uses_bounded_five_official_pages_without_external_fetch(self):
        cid=self.create()
        fake=self.fake_research(
            "fake-mb.example",[])
        with patch.object(CONTACT.PWR,"research_website",
                          return_value=fake) as crawler:
            result=RESEARCH.run_once()
        self.assertEqual(result["action"],"researched")
        self.assertTrue(crawler.called)
        self.assertTrue(all(x.kwargs.get("max_pages")==5
                            for x in crawler.call_args_list))
        with self.conn() as c:
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_overdue_retry_not_rescheduled_forever_after_30min_deadline(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("UPDATE crm_customer_intake SET created_at='2000-01-01 00:00:00' WHERE customer_id=?",(cid,))
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='retry',due_at='2000-01-02 00:00:00',attempts=1
                WHERE customer_id=?""",(cid,))
            c.commit()
        result=RESEARCH.run_once(research_fn=self.fake_research)
        self.assertEqual(result["action"],"researched")
        with self.conn() as c:
            job=c.execute("SELECT status,attempts FROM crm_intake_research_jobs WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(job),("done",2))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_transient_fetch_failure_is_bounded_and_never_unholds(self):
        cid=self.create()
        def fails(url,products):
            raise RuntimeError("fake network problem")
        result=RESEARCH.run_once(research_fn=fails)
        self.assertEqual(result["action"],"retry")
        with self.conn() as c:
            j=c.execute("SELECT * FROM crm_intake_research_jobs").fetchone()
            self.assertEqual(j["attempts"],1)
            self.assertEqual(j["status"],"retry")
            self.assertEqual(c.execute("SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
        self.assertEqual(RESEARCH.run_once(research_fn=fails)["action"],"idle")

    def test_old_size_ceiling_failure_gets_one_audited_strategy_retry(self):
        cid=self.create()
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human',attempts=3,
                last_error='needs_manual_review: official document exceeds size cap'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_oversize_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_official_oversize_recovery(c),[])
            c.commit()
            row=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs "
                "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(row),(
                "retry",3,RESEARCH.OVERSIZE_RESEARCH_RECOVERY_VERSION))
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='crm_intake_research_jobs'
                     AND field='official_oversize_research_recovery'"""
            ).fetchone()[0],1)
            # An extra attempt that still fails is terminal again. It may
            # not be retried indefinitely, even if it contains the same error.
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human',attempts=4,
                last_error='official document exceeds size cap'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_oversize_recovery(c),[])
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox"
            ).fetchone()[0],0)

    def test_other_research_failures_are_not_requeued_by_oversize_policy(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs
                SET status='needs_human', attempts=3,
                    last_error='official_company_domain_unverified'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_oversize_recovery(c),[])

    def test_exhausted_old_oversize_recovery_allows_one_semantic_strategy(self):
        cid=self.create()
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human',attempts=3,
                last_error='official document exceeds size cap'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_oversize_recovery(c),[cid])
            # The previous strategy did not resolve the oversized HTML.
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human',attempts=4,
                last_error='needs_manual_review: official document exceeds size cap'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_semantic_extraction_recovery(c),[cid])
            self.assertEqual(RESEARCH.requeue_official_semantic_extraction_recovery(c),[])
            c.commit()
            row=c.execute("""SELECT status,attempts,last_error
                FROM crm_intake_research_jobs WHERE customer_id=?""",(cid,)).fetchone()
            self.assertEqual(tuple(row),
                             ("retry",4,RESEARCH.SEMANTIC_EXTRACT_RECOVERY_VERSION))
            self.assertEqual(c.execute("""SELECT COUNT(*) FROM change_log
                WHERE entity='crm_intake_research_jobs'
                  AND field='official_semantic_extraction_recovery'""").fetchone()[0],1)
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human',attempts=5,
                last_error='official document exceeds size cap'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_semantic_extraction_recovery(c),[])
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_semantic_recovery_never_bypasses_previous_strategy_budget(self):
        cid=self.create()
        with self.conn() as c:
            RESEARCH.enqueue(c)
            c.execute("""UPDATE crm_intake_research_jobs SET
                status='needs_human',attempts=4,
                last_error='official document exceeds size cap'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_semantic_extraction_recovery(c),[])
            c.execute("""UPDATE crm_intake_research_jobs SET
                last_error='official_company_domain_unverified'
                WHERE customer_id=?""",(cid,))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_semantic_extraction_recovery(c),[])

    def test_completed_no_mailbox_requeues_once_for_official_navigation_only(self):
        cid=self.create()
        with self.conn() as c:
            self.assertEqual(RESEARCH.enqueue(c),1)
            c.execute(
                """UPDATE crm_intake_research_jobs SET status='done',attempts=1,
                   result_json='{"official_evidence":2}',
                   updated_at='2000-01-01 00:00:00'
                   WHERE customer_id=?""",(cid,))
            c.execute(
                """INSERT INTO crm_intake_trial_jobs
                   (customer_id,stage,attempts,next_attempt_at,last_error,updated_at)
                   VALUES(?,'needs_human',0,?,
                          'official_contact_missing_or_suppressed',?)""",
                (cid,db.now_str(),db.now_str()))
            c.commit()
            self.assertEqual(RESEARCH.requeue_official_gateway_after_contact_gap(c),[cid])
            self.assertEqual(RESEARCH.requeue_official_gateway_after_contact_gap(c),[])
            c.commit()
            j=c.execute(
                "SELECT status,attempts,last_error FROM crm_intake_research_jobs "
                "WHERE customer_id=?",(cid,)).fetchone()
            self.assertEqual(tuple(j),(
                "retry",1,"official_gateway_navigation_retry_v1"))
            self.assertEqual(c.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='crm_intake_research_jobs'
                     AND field='official_gateway_navigation_recovery'"""
            ).fetchone()[0],1)
            self.assertEqual(c.execute(
                "SELECT excluded FROM customers WHERE id=?",(cid,)
            ).fetchone()[0],1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_prescreened_contact_page_is_crawled_first_not_blindly_trusted(self):
        with self.conn() as c:
            vals=INTAKE.cleaned(INTAKE.Lead(
                company_name="Fake Curated Masterbatch Ltd",
                website="https://curated-mb.example",country="India",
                official_contact_email="info@curated-mb.example",
                official_contact_url="https://curated-mb.example/contact"))
            created=INTAKE.submit(c,vals,owner="usr_alex",
                                  source="manual_quick",direct=True)
            c.commit()
        visited=[]
        def fake(site,products):
            visited.append(site)
            if site=="https://curated-mb.example/contact":
                return {"website":site,"pages":[{"url":site,
                    "text":"Contact us at info@curated-mb.example"}],
                    "contacts":[{"email":"info@curated-mb.example",
                        "source_type":"company_contact_page","source_url":site,
                        "verification_status":"unverified","is_gateway":True}],
                    "contact_research_status":"general_contact_only",
                    "company_type":None,"matches":[],"errors":[]}
            return {"website":"https://curated-mb.example",
                "pages":[{"url":"https://curated-mb.example",
                    "text":"Fake Curated Masterbatch Ltd is a film masterbatch maker"}],
                "contacts":[],"contact_research_status":"none",
                "company_type":"masterbatch","matches":[],"errors":[]}
        result=RESEARCH.run_once(research_fn=fake)
        self.assertEqual(result["action"],"researched")
        self.assertEqual(visited[0],"https://curated-mb.example/contact")
        self.assertEqual(len(visited),2)
        with self.conn() as c:
            lead=c.execute(
                "SELECT * FROM crm_customer_intake WHERE customer_id=?",
                (created["customer_id"],)).fetchone()
            self.assertEqual(lead["official_contact_email"],"info@curated-mb.example")
            contact=c.execute("SELECT * FROM contacts WHERE customer_id=?",
                              (created["customer_id"],)).fetchone()
            self.assertEqual(contact["verify_result"],"待核验")
            self.assertEqual(contact["is_do_not_send"],0)
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
