"""Only synthetic domains, fake public search and fake downloaded pages."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import lanjing_procurement_contact_research_service as P


class ProcurementEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/"synthetic.sqlite")
        with db.get_conn(self.path) as conn:
            db.init_db(conn)
            conn.execute(
                """INSERT INTO customers(
                  id,name,domain,country,status,source_primary,
                  excluded,created_at,updated_at)
                  VALUES('CUS-SYNTH','ALOK MASTER BATCHES PVT LTD',
                         'alokmasterbatches.example','India',
                         '待开发','Customer Intake',0,
                         '2026-11-12 09:00:00','2026-11-12 09:00:00')""")
            conn.execute(
                """INSERT INTO contacts(id,customer_id,email,email_type,
                       verify_result,email_mx,verified_at,is_do_not_send,
                       source)
                   VALUES('CON-INFO','CUS-SYNTH',
                          'info@alokmasterbatches.example','general',
                          '通过',1,'2026-11-12 09:00:00',0,
                          'Agent官网研究:https://alokmasterbatches.example/contact')""")
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,
                   subject,status,approval_status,created_at,updated_at)
                   VALUES('EML-SYNTH','CUS-SYNTH','CON-INFO',
                          'info@alokmasterbatches.example','HALS for UV masterbatch',
                          'awaiting_approval','awaiting_approval',
                          '2026-11-12 09:00:00','2026-11-12 09:00:00')""")
            conn.commit()

    def conn(self):
        return db.get_conn(self.path)

    def _hits(self, query, limit):
        self.assertLessEqual(limit, P.MAX_RESULTS_PER_QUERY)
        if "association" in query or "PLEXCONCIL" in query:
            return [{
                "title":"PLEXCONCIL 2023-2024 - ALOK MASTERBATCHES PRIVATE LIMITED",
                "description":"ALOK MASTER BATCHES PVT LTD procurement directory",
                "url":"https://public-association.org/roster.pdf",
            }]
        if "procurement purchasing head" in query:
            return [{
                "title":"ALOK MASTER BATCHES PVT LTD Ajit Singh Group Purchase Head",
                "description":"ALOK MASTER BATCHES PVT LTD Ajit Singh Group Purchase Head "
                              "ajitsingh@alokindustries.example",
                "url":"https://public-people.org/alok-contacts",
            }]
        if "customs" in query:
            return [{
                "title":"ALOK MASTER BATCHES PVT LTD import raw materials",
                "description":"ALOK MASTER BATCHES PVT LTD customs trade listing",
                "url":"https://public-import-records.org/company/alok",
            }]
        return []

    def _pages(self, url):
        pages={
            "https://public-association.org/roster.pdf":
                "Member Directory 2023–2024\n"
                "ALOK MASTER BATCHES PRIVATE LIMITED: "
                "Raw Materials Purchase Department "
                "purchase@alokindustries.example\n"
                "Other company info@otherco.example",
            "https://public-people.org/alok-contacts":
                "ALOK MASTER BATCHES PVT LTD\n"
                "Ajit Singh — Group Purchase Head\n"
                "ajitsingh@alokindustries.example",
            "https://public-import-records.org/company/alok":
                "ALOK MASTER BATCHES PVT LTD importer 2021 record\n"
                "Procurement team: procurement@alokmasterbatches.example",
        }
        return pages[url]

    def test_verified_phone_only_card_research_is_prioritized_without_unlock(self):
        # Two leads wait for procurement research. A verified official
        # phone-only intake has stronger need than a newer generic account.
        with self.conn() as conn:
            conn.execute(
                """INSERT INTO customers(id,name,country,domain,status,excluded,
                   source_primary,created_at,updated_at)
                   VALUES('CUS-NEW','NEWER SYNTHETIC CHEMICALS LTD','India',
                          'newersynthetic.example','待开发',0,'Customer Intake',
                          '2026-11-12 11:00:00','2026-11-12 11:00:00')""")
            conn.execute(
                """INSERT INTO crm_intake_trial_jobs(
                   customer_id,stage,next_attempt_at,updated_at)
                   VALUES('CUS-SYNTH','card_phone_research_deferred',
                          '2026-11-12 09:10:00','2026-11-12 09:10:00')""")
            conn.execute(
                """INSERT INTO crm_customer_intake(
                   id,owner_user_id,source,request_key,status,customer_id,
                   created_at,updated_at)
                   VALUES('INT-SYNTH','usr_alex','manual_quick','card-test',
                          'created_hold','CUS-SYNTH',
                          '2026-11-12 09:00:00','2026-11-12 09:00:00')""")
            conn.execute(
                """INSERT INTO crm_intake_research_jobs(
                   id,intake_id,customer_id,status,due_at,result_json,
                   created_at,updated_at)
                   VALUES('IRJ-SYNTH','INT-SYNTH','CUS-SYNTH','done',
                         '2026-11-12 09:00:00',?,
                         '2026-11-12 09:00:00','2026-11-12 09:10:00')""",
                (json.dumps({"official_evidence":2}),))
            conn.commit()
            P.ensure_schema(conn)
            selected=P._next_customer(conn,"2026-11-12 12:00:00")
            self.assertEqual(selected["id"],"CUS-SYNTH")
            # Research priority is not permission to approve or send.
            original=conn.execute(
                "SELECT status,to_addr,approved_at FROM email_outbox "
                "WHERE id='EML-SYNTH'").fetchone()
            self.assertEqual(tuple(original),
                             ("awaiting_approval","info@alokmasterbatches.example",None))

    def test_korean_legal_suffix_search_does_not_preserve_orphan_punctuation(self):
        terms=P.queries({"name":"Korea ABC Co., Ltd.","country":"韩国"})
        self.assertEqual(len(terms),6)
        self.assertTrue(all('"Korea ABC"' in query for _,query in terms))
        self.assertFalse(any(" ., ." in query for _,query in terms))
        self.assertFalse(any("Korea ABC ., ." in query for _,query in terms))
        by_cat=dict(terms)
        self.assertIn("South Korea",by_cat["purchase_roles"])
        self.assertNotIn("韩国",by_cat["purchase_roles"])

    def test_chinese_country_names_mapped_to_english_in_procurement_queries(self):
        india=dict(P.queries({"name":"BabanPlastic","country":"印度"}))
        self.assertIn("India",india["purchase_roles"])
        self.assertIn("PLEXCONCIL",india["association_roster"])
        self.assertNotIn("印度",india["purchase_roles"])
        ph=dict(P.queries({"name":"First In Colours","country":"菲律宾"}))
        self.assertIn("Philippines",ph["purchase_roles"])
        self.assertIn("PPIA",ph["association_roster"])
        self.assertNotIn("菲律宾",ph["purchase_roles"])
        unknown=dict(P.queries({"name":"Example Plastics","country":"待确认"}))
        self.assertNotIn("待确认",unknown["purchase_roles"])
        self.assertNotIn("  ",unknown["purchase_roles"])

    def test_malformed_offtopic_audit_gets_one_priority_research_retry(self):
        # A flawed prior search left a phone-only company idle for 30 days.
        # A parser repair can reuse the existing auditable row once, without
        # clearing attempts or making any contact automatically sendable.
        with self.conn() as conn:
            P.ensure_schema(conn)
            conn.execute(
                """INSERT INTO crm_procurement_research(
                  customer_id,version,status,attempt_count,next_due_at,
                  queries_json,findings_json,created_at,updated_at)
                  VALUES('CUS-SYNTH',?,'done_no_buyer',1,'2026-12-12 00:00:00',
                         ?,'[]','2026-11-12 00:00:00','2026-11-12 01:00:00')""",
                (P.VERSION,json.dumps([{
                    "category":"purchase_roles",
                    "query":'("ALOK MASTER BATCHES ., .") India buyer',
                    "status":"off_topic_results_not_company_evidence"
                }])))
            conn.commit()
            selected=P._next_customer(conn,'2026-11-12 09:00:00')
            self.assertEqual(selected["id"],"CUS-SYNTH")
            audit=conn.execute(
                "SELECT attempt_count FROM crm_procurement_research "
                "WHERE customer_id='CUS-SYNTH'").fetchone()
            self.assertEqual(audit["attempt_count"],1)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_ai_completed_but_zero_company_source_is_bounded_retry(self):
        real_get=db.get_conn
        def unrelated(query,limit):
            return [{"title":"Unrelated encyclopedia",
                     "url":"https://unrelated-source.org/history",
                     "description":"A generic industry overview"}]
        with patch("db.get_conn",side_effect=lambda path=None:real_get(self.path)),\
             patch("company_runtime_scope.active_company",return_value="LANJING"):
            result=P.run_batch(
                search_fn=unrelated,
                fetch_fn=lambda _:self.fail("No source should match"),
                provider_fn=lambda context:{"contacts":[]})
        self.assertEqual(result["results"][0]["action"],"retry",result)
        with self.conn() as conn:
            r=conn.execute("SELECT status,attempt_count,last_error,next_due_at "
                "FROM crm_procurement_research WHERE customer_id='CUS-SYNTH'").fetchone()
            self.assertEqual(r["status"],"retry")
            self.assertEqual(r["attempt_count"],1)
            self.assertEqual(r["last_error"],"public_sources_off_topic_or_unavailable")
            self.assertTrue(r["next_due_at"])
            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_uncertain_provider_result_is_quarantined_not_no_buyer_or_retry(self):
        import email_ai_provider as A
        from unittest.mock import Mock
        real_get=db.get_conn
        provider=Mock(side_effect=A.ProviderResultUncertain("synthetic unverified result"))
        with patch("db.get_conn",side_effect=lambda path=None:real_get(self.path)), \
             patch("company_runtime_scope.active_company",return_value="LANJING"):
            result=P.run_batch(search_fn=lambda *_:[],fetch_fn=lambda _:"",
                               provider_fn=provider)
            self.assertEqual(result["results"][0]["action"],"result_review",result)
            second=P.run_batch(search_fn=lambda *_:[],fetch_fn=lambda _:"",
                               provider_fn=provider)
            self.assertEqual(second["results"][0]["action"],"idle")
        provider.assert_called_once()
        with self.conn() as conn:
            row=conn.execute("SELECT status,next_due_at,last_error FROM crm_procurement_research WHERE customer_id='CUS-SYNTH'").fetchone()
            self.assertEqual(tuple(row),("result_review",None,"provider_result_uncertain"))
            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)

    def test_required_six_source_classes_are_covered(self):
        groups={x[0] for x in P.queries(
            {"name":"ALOK MASTER BATCHES PVT LTD","country":"India"})}
        self.assertEqual(groups,{
            "purchase_roles","association_roster","import_export",
            "exhibitor_catalogue","professional_profiles","purchase_department"})

    def test_search_and_documents_produce_real_only_historical_candidates(self):
        customer={"name":"ALOK MASTER BATCHES PVT LTD",
                  "domain":"alokmasterbatches.example","country":"India"}
        result=P.investigate(customer,search_fn=self._hits,fetch_fn=self._pages)
        self.assertEqual(len(result["coverage"]),6)
        self.assertTrue(result["all_channels_attempted"])
        emails={x["email"] for x in result["findings"] if x.get("email")}
        self.assertIn("ajitsingh@alokindustries.example",emails)
        self.assertIn("purchase@alokindustries.example",emails)
        self.assertIn("procurement@alokmasterbatches.example",emails)
        self.assertNotIn("info@otherco.example",emails)
        self.assertFalse(any(x.get("verified") for x in result["findings"]))
        self.assertTrue(all(x["publication_status"]==
                             "historical_or_date_unconfirmed"
                             for x in result["findings"]))
        return result

    def test_store_candidate_evidence_without_mail_or_verified_claim(self):
        with self.conn() as conn:
            customer=dict(conn.execute("SELECT * FROM customers WHERE id='CUS-SYNTH'").fetchone())
            result=P.investigate(customer,search_fn=self._hits,fetch_fn=self._pages)
            saved=P.persist(conn,customer,result)
            self.assertGreaterEqual(len(saved["created"]),2)
            self.assertEqual(len(saved["conflicts"]),0)
            saved2=P.persist(conn,customer,result)
            self.assertEqual(saved2["created"],[])
            named=conn.execute("SELECT * FROM contacts WHERE email=?",
                       ("ajitsingh@alokindustries.example",)).fetchone()
            self.assertIsNotNone(named)
            self.assertEqual(named["verify_result"],"待核验")
            self.assertIsNone(named["verified_at"])
            self.assertIsNone(named["email_mx"])
            self.assertIn("跨域邮箱必须核验企业关联",named["notes"])
            self.assertTrue(named["source"].startswith(P.SOURCE_PREFIX))
            self.assertEqual(conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],1)
            old=conn.execute("SELECT status,to_addr FROM email_outbox "
                             "WHERE id='EML-SYNTH'").fetchone()
            self.assertEqual(tuple(old),("awaiting_approval",
                                         "info@alokmasterbatches.example"))

    def test_no_hallucinated_email_or_false_company_identity(self):
        customer={"name":"ALOK MASTER BATCHES PVT LTD",
                  "domain":"alokmasterbatches.example"}
        bad=P._extract(
            "The OTHER INDUSTRIES LTD Purchasing Manager is Ravi Singh "
            "ravi.singh@other.example",customer,
            "https://public-directory.org/other","association_roster",
            fetched=True)
        self.assertEqual(bad,[])
        generic=P._extract(
            "ALOK MASTER BATCHES PVT LTD info@alokmasterbatches.example "
            "grievancecell@alokmasterbatches.example",
            customer,"https://public-directory.org/alok","association_roster",
            fetched=True)
        self.assertEqual(generic,[])

    def test_long_directory_pdf_can_find_company_on_page_28(self):
        from unittest.mock import patch
        class Page:
            def __init__(self,text):self.text=text
            def get_textpage(self):return self
            def get_text_range(self):return self.text
            def close(self):pass
        class Document:
            def __init__(self):self.pages=[Page("Other manufacturer products") for _ in range(33)]
            def __len__(self):return len(self.pages)
            def __getitem__(self,index):
                if index==27:return Page(
                    "PLEXCONCIL 2023-24 ALOK MASTERBATCHES PRIVATE LIMITED "
                    "Raw Materials Procurement purchase@alokindustries.example")
                return self.pages[index]
            def close(self):pass
        with patch("pypdfium2.PdfDocument",return_value=Document()):
            output=P._pdf_company_text(b"%PDF-1.7 synthetic",
                 "ALOK MASTER BATCHES PVT LTD")
        self.assertIn("purchase@alokindustries.example",output)
        self.assertIn("ALOK MASTERBATCHES PRIVATE LIMITED",output)
        matches=P._extract(output,{"name":"ALOK MASTER BATCHES PVT LTD",
               "domain":"alokmasterbatches.example"},
               "https://public-association.org/roster.pdf","association_roster",fetched=True)
        self.assertEqual([x["email"] for x in matches],
                         ["purchase@alokindustries.example"])

    def test_ai_provider_fallback_extracts_only_quoted_company_buyer(self):
        customer={"name":"ALOK MASTER BATCHES PVT LTD",
                  "domain":"alokmasterbatches.example","country":"India"}
        def fake_provider(context):
            self.assertEqual(context["public_company"]["name"],customer["name"])
            self.assertNotIn("customer_inbound_emails",context)
            return {"contacts":[{
                "source_url":"https://public-association.org/alok-buyer.html",
                "name":"Ajit Singh","email":"ajitsingh@alokindustries.example",
                "job_title":"Group Purchase Head","source_year":"2021",
                "source_kind":"association",
                "company_relation":"historical_group_shared_domain",
                "evidence_excerpt":(
                    "ALOK MASTER BATCHES PVT LTD Ajit Singh "
                    "Group Purchase Head ajitsingh@alokindustries.example")
            },{
                "source_url":"https://public-association.org/alok-buyer.html",
                "name":"Invented Buyer","email":"fake@alokindustries.example",
                "job_title":"Purchase Director","source_year":"2021",
                "source_kind":"association","company_relation":"unknown",
                "evidence_excerpt":"ALOK MASTER BATCHES PVT LTD "
                                   "Group Purchase Head (no email)"}]}
        output=P.investigate(customer,search_fn=lambda *_:[],
                provider_fn=fake_provider,fetch_fn=lambda _:
                "ALOK MASTER BATCHES PVT LTD Ajit Singh Group Purchase Head "
                "ajitsingh@alokindustries.example")
        emails=[x.get("email") for x in output["findings"]]
        self.assertEqual(emails,["ajitsingh@alokindustries.example"])
        self.assertEqual(output["ai_fallback_status"],"completed")
        self.assertTrue(output["findings"][0]["fetched"])
        self.assertEqual(output["sources_checked"][-1],"ai_live_public_source")
        self.assertEqual(len(output["coverage"]),7)

    def test_ai_budget_deferred_does_not_fabricate_research_success(self):
        customer={"name":"ALOK MASTER BATCHES PVT LTD",
                  "domain":"alokmasterbatches.example","country":"India"}
        res=P.investigate(customer,search_fn=lambda *_:[],
                          ai_allowed=False,
                          provider_fn=lambda _:self.fail("daily budget exceeded"))
        self.assertEqual(res["ai_fallback_status"],"daily_budget_deferred")
        self.assertEqual(res["findings"],[])
        self.assertEqual(len(res["coverage"]),6)

    def test_new_provider_task_is_allowlisted_and_read_only(self):
        import provider_usage_policy as U
        import provider_research_policy as R
        import email_ai_provider as A
        task="discover_procurement_contacts_v1"
        self.assertEqual(U.require_task(task)["category"],"semantic_research")
        self.assertTrue(R.enabled(task))
        self.assertIn("No private LinkedIn",R.instructions(task))
        schema=A._codex_schema(task)
        self.assertIn("contacts",schema["properties"])
        self.assertIn("research",schema["properties"])
        self.assertEqual(schema["properties"]["contacts"]["maxItems"],12)

    def test_source_weakness_does_not_upgrade_to_approved(self):
        customer={"name":"ALOK MASTER BATCHES PVT LTD",
                  "domain":"alokmasterbatches.example"}
        result=P._extract(
            "ALOK MASTER BATCHES PVT LTD Purchase Manager "
            "purchase@alokindustries.example",customer,
            "https://public-association.org/old-roster","association_roster",
            fetched=False)
        self.assertEqual(len(result),1)
        self.assertFalse(result[0]["fetched"])
        self.assertEqual(result[0]["company_association"],
                         "cross_domain_requires_verification")
        with self.conn() as conn:
            saved=P.persist(conn,dict(conn.execute(
                "SELECT * FROM customers WHERE id='CUS-SYNTH'").fetchone()),
                {"findings":result})
            row=conn.execute("SELECT * FROM contacts WHERE id=?",
                             (saved["created"][0]["id"],)).fetchone()
            self.assertEqual(row["verify_note"],
                             "public_cross_domain_or_identity_unverified_needs_research")
            # purchase@ is an explicit department route, not company info.
            # Identity/source classification cannot change its verification.
            self.assertEqual(row["email_type"],"department")
            self.assertIsNone(row["name"])
            self.assertEqual(row["verify_result"],"待核验")
            self.assertIsNone(row["verified_at"])

    def test_validated_department_route_outranks_generic_info_without_auto_send(self):
        import lanjing_intake_trial_service as TRIAL
        customer_id="CUS-SYNTH"
        with self.conn() as conn:
            customer=dict(conn.execute(
                "SELECT * FROM customers WHERE id=?",(customer_id,)).fetchone())
            evidence=P._extract(
                "ALOK MASTER BATCHES PVT LTD Procurement Department "
                "purchase@alokmasterbatches.example",
                customer,"https://public-association.org/member/alok",
                "association_roster",fetched=True)
            self.assertEqual(len(evidence),1)
            saved=P.persist(conn,customer,{"findings":evidence})
            self.assertEqual(len(saved["created"]),1)
            before=TRIAL._candidate(conn,customer)
            self.assertEqual(before["email"],"info@alokmasterbatches.example")
            mx=P.verify_pending_departments(
                conn,check_fn=lambda email,check_mx:{
                    "result":"通过","mx_status":"ok"},limit=2)
            self.assertEqual(mx["verified"],1,mx)
            selected=TRIAL._candidate(conn,customer)
            self.assertEqual(selected["email"],
                             "purchase@alokmasterbatches.example")
            self.assertFalse(selected["_personal_priority"])
            self.assertIn("不证明具体邮箱收件人",selected["verify_note"])
            original=conn.execute(
                "SELECT status,to_addr,approved_at FROM email_outbox "
                "WHERE id='EML-SYNTH'").fetchone()
            self.assertEqual(tuple(original),(
                "awaiting_approval","info@alokmasterbatches.example",None))

    def test_cross_domain_procurement_requires_first_party_company_association(self):
        import lanjing_intake_trial_service as TRIAL
        with self.conn() as conn:
            customer=dict(conn.execute(
                "SELECT * FROM customers WHERE id='CUS-SYNTH'").fetchone())
            evidence=P._extract(
                "ALOK MASTERBATCHES PRIVATE LIMITED Raw Materials "
                "Procurement purchase@related-business.org",
                customer,"https://public-association.org/roster.pdf",
                "association_roster",fetched=True)
            self.assertEqual(len(evidence),1,evidence)
            item=P.persist(conn,customer,{"findings":evidence})["created"][0]
            # A third-party association is not sufficient to establish
            # which group/domain controls the address today.
            self.assertFalse(P._first_party_published_related_domain(
                conn,customer["id"],customer["domain"],"related-business.org"))
            rejected=P.verify_pending_departments(
                conn,check_fn=lambda email,check_mx:self.fail("unrelated alias checked"))
            self.assertEqual(rejected["checked"],0)
            self.assertEqual(TRIAL._candidate(conn,customer)["email"],
                             "info@alokmasterbatches.example")
            # Real customer's own WEBSITE independently publishes its
            # general company inquiry mailbox on the related email domain.
            conn.execute(
                """INSERT INTO contacts(id,customer_id,email,source,
                   is_do_not_send,verify_result)
                   VALUES('CON-RELATED','CUS-SYNTH','info@related-business.org',
                    'Agent官网研究:https://alokmasterbatches.example/contact',
                    0,'待核验')""")
            self.assertTrue(P._first_party_published_related_domain(
                conn,customer["id"],customer["domain"],"related-business.org"))
            verified=P.verify_pending_departments(
                conn,check_fn=lambda email,check_mx:{"result":"通过","mx_status":"ok"})
            self.assertEqual(verified["verified"],1)
            saved=conn.execute("SELECT * FROM contacts WHERE id=?",
                         (item["id"],)).fetchone()
            self.assertEqual(saved["verify_result"],"通过")
            self.assertIn("官网关联域名得到额外佐证",saved["verify_note"])
            # The original EML is unchanged; buyer route wins only on
            # NEXT draft/recipient selection after human review.
            self.assertEqual(TRIAL._candidate(conn,customer)["email"],
                             "purchase@related-business.org")
            old=conn.execute("SELECT status,to_addr,approved_at FROM email_outbox "
                             "WHERE id='EML-SYNTH'").fetchone()
            self.assertEqual(tuple(old),("awaiting_approval",
                         "info@alokmasterbatches.example",None))

    def test_search_index_only_department_is_not_mx_auto_promoted(self):
        with self.conn() as conn:
            customer=dict(conn.execute("SELECT * FROM customers WHERE id='CUS-SYNTH'").fetchone())
            ev=P._extract(
                "ALOK MASTER BATCHES PVT LTD Procurement "
                "purchase@alokmasterbatches.example",
                customer,"https://public-directory.org/result",
                "purchase_department",fetched=False)
            saved=P.persist(conn,customer,{"findings":ev})
            called=[]
            out=P.verify_pending_departments(
                conn,check_fn=lambda email,check_mx:called.append(email),limit=1)
            self.assertEqual(out["checked"],0)
            self.assertEqual(called,[])
            self.assertEqual(conn.execute(
                "SELECT verify_result FROM contacts WHERE id=?",
                (saved["created"][0]["id"],)).fetchone()[0],"待核验")

    def test_full_job_records_coverage_and_preserves_approval(self):
        from unittest.mock import patch as mock
        real_get=db.get_conn
        with mock("db.get_conn",side_effect=lambda path=None:real_get(self.path)),\
             mock("company_runtime_scope.active_company",return_value="LANJING"):
            run=P.run_batch(limit=1,search_fn=self._hits,fetch_fn=self._pages)
            second=P.run_batch(limit=1,
                       search_fn=lambda *_:self.fail("must not research again"),
                       fetch_fn=lambda *_:self.fail("must not fetch again"))
        self.assertEqual(run["researched"],1,run)
        self.assertTrue(run["results"][0]["research_only"])
        self.assertEqual(second["results"][0]["action"],"idle")
        with self.conn() as conn:
            journal=conn.execute(
                "SELECT * FROM crm_procurement_research WHERE customer_id='CUS-SYNTH'"
            ).fetchone()
            self.assertEqual(journal["version"],P.VERSION)
            self.assertEqual(journal["attempt_count"],1)
            covered=json.loads(journal["covered_sources_json"])
            self.assertEqual(len(covered),7)  # first-party/prior-source + six searches
            self.assertGreaterEqual(len(json.loads(journal["findings_json"])),2)
            original=conn.execute("SELECT status,approval_status,to_addr FROM "
                 "email_outbox WHERE id='EML-SYNTH'").fetchone()
            self.assertEqual(tuple(original),(
                "awaiting_approval","awaiting_approval","info@alokmasterbatches.example"))

    def test_all_search_engines_empty_retry_without_false_success(self):
        real_get=db.get_conn
        with patch("db.get_conn",side_effect=lambda path=None:real_get(self.path)),\
             patch("company_runtime_scope.active_company",return_value="LANJING"):
            output=P.run_batch(search_fn=lambda *_:[],fetch_fn=lambda *_:
                               self.fail("must not fetch any documents"))
        self.assertEqual(output["results"][0]["action"],"retry")
        with self.conn() as conn:
            record=conn.execute(
                "SELECT covered_sources_json,next_due_at FROM "
                "crm_procurement_research WHERE customer_id='CUS-SYNTH'").fetchone()
            self.assertEqual(len(json.loads(record["covered_sources_json"])),7)
            self.assertTrue(record["next_due_at"])

    def test_all_search_providers_down_are_recorded_for_retry(self):
        real_get=db.get_conn
        with patch("db.get_conn",side_effect=lambda path=None:real_get(self.path)),\
             patch("company_runtime_scope.active_company",return_value="LANJING"):
            result=P.run_batch(search_fn=lambda *_:(_ for _ in ()).throw(
                RuntimeError("synthetic search outage")),
                fetch_fn=lambda *_:self.fail("must not fetch"))
        self.assertEqual(result["results"][0]["action"],"retry")
        with self.conn() as conn:
            journal=conn.execute("SELECT status,attempt_count,queries_json FROM "
                 "crm_procurement_research WHERE customer_id='CUS-SYNTH'").fetchone()
            self.assertEqual(journal["attempt_count"],1)
            self.assertEqual(len(json.loads(journal["queries_json"])),8)


if __name__=="__main__":
    unittest.main()
