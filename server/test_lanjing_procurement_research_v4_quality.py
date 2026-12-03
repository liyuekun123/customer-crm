"""Synthetic evidence snapshots model three production failure patterns.

All search/fetch/provider actions are injected; never call real customer sites.
"""
import json
import sqlite3
import unittest
from unittest import mock
from unittest.mock import Mock

import db
import lanjing_contact_research_context as C
import lanjing_procurement_contact_research_service as P


HIGHGRADE = (
    "High Grade Industries (I) Pvt Ltd. "
    "Ishan Singh Kohli Business Director ishan@highgrade.in."
)
BOLD = (
    "Bold Vision Sdn Bhd. Joseph Loh Managing Director. "
    "Jimmy Chuah Sales & Marketing Manager."
)
EVERGREEN = (
    "Evergreen Color Industrial Company. "
    "Mohammad Safeek R&D Manager."
)


class BetterResearchBenchmark(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,domain,country,status,excluded,
               source_primary,created_at,updated_at)
               VALUES('CUS-SYN','ao-168','highgrade.in','India','待开发',
                      0,'synthetic-test','2026-11-23','2026-11-23')""")
        self.conn.execute(
            """INSERT INTO contacts(
               id,customer_id,email,role,source,verify_result,is_do_not_send)
               VALUES('CON-SYN','CUS-SYN','ishan@highgrade.in','sales',
                      'LUOKE historical import','待核验',0)""")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_fixture_detection_before_after_and_negative(self):
        # Prior read-only audit of 2026-11-23 original extractor: 0/3.
        # These are illustrative source excerpts, not live verification.
        fixture = (
            ({"name":"High Grade Industries","domain":"highgrade.in"},
             HIGHGRADE,"https://highgrade.in/team",1),
            ({"name":"Bold Vision","domain":"boldvision.com.my"},
             BOLD,"https://boldvision.com.my/team",2),
            ({"name":"Evergreen Color Industrial Company",
              "domain":"evergreencolor.com"},
             EVERGREEN,"https://evergreencolor.com/team",1),
        )
        counts=[]
        for customer,body,url,expected in fixture:
            leads=P._extract(body,customer,url,"first_party",fetched=True)
            self.assertEqual(len(leads),expected,(url,leads))
            counts.append(len(leads))
            self.assertTrue(all(not lead.get("verified_at") for lead in leads))
        self.assertEqual(counts,[1,2,1])
        self.assertEqual(P._extract(
            "Other Supplier Ltd. Ronald Buyer Procurement Manager "
            "ronald@other.example",
            {"name":"Evergreen Color Industrial Company",
             "domain":"evergreencolor.com"},
            "https://external-directory.org/other","association_roster",
            fetched=True),[])
        self.assertFalse(C.suspicious_name("3R Polymers"))
        self.assertTrue(C.suspicious_name("ao-168"))

    def test_real_site_excerpt_regressions_for_capitalized_names_and_directory_labels(self):
        cases=[
            ("https://highgrade.in/about-us/",
             {"name":"Highgrade Industries","domain":"highgrade.in"},
             "High Grade Industries India polymer masterbatch. "
             "Mr. ISHAN SINGH KOHLI Business Director Has obtained his degree. "
             "Mr. Shulin Kohli Technical Director",
             {"Ishan Singh Kohli","Shulin Kohli"}),
            ("https://www.mpmadirectory.org.my/members/bold-vision-sdn-bhd",
             {"name":"Bold Vision","domain":"boldvision.com.my"},
             "Bold Vision Sdn Bhd Company Bold Vision Sdn Bhd "
             "Chief Executive Joseph Loh CEO Position Managing Director "
             "Business Enquiry Jimmy Chuah Business Contact Person Position "
             "Sales & Marketing Manager",
             {"Joseph Loh","Jimmy Chuah"}),
            ("https://evergreencolor.com/",
             {"name":"Evergreen Color Industrial Company",
              "domain":"evergreencolor.com"},
             "Evergreen Color Industrial Company. Cookie Settings "
             "Preferences Preferences The technical cookies "
             "Statistics Statistics The technical cookies "
             "Marketing Marketing The technical cookies",
             set()),
        ]
        for url,customer,source,expected in cases:
            with self.subTest(url=url):
                leads=P._extract(source,customer,url,"real_source",fetched=True)
                self.assertEqual({x["name"] for x in leads if x["name"]},expected,leads)
                self.assertTrue(all(x["email"] is None for x in leads))

    def test_product_grade_identity_stops_search_without_official_evidence(self):
        search=Mock(side_effect=AssertionError("invalid identity must not search"))
        provider=Mock(side_effect=AssertionError("no AI credit for bad identity"))
        result=P._run_one(
            self.conn,search_fn=search,provider_fn=provider,
            fetch_fn=lambda url:"Unrelated industrial products.",
            current="2026-11-23 10:00:00")
        self.assertEqual(result["action"],"identity_hold",result)
        self.assertEqual(result["search_credits_used"],0)
        search.assert_not_called()
        provider.assert_not_called()
        self.assertEqual(self.conn.execute(
            "SELECT name FROM customers WHERE id='CUS-SYN'"
        ).fetchone()[0],"ao-168")
        self.assertEqual(self.conn.execute(
            "SELECT attempt_count FROM crm_procurement_research "
            "WHERE customer_id='CUS-SYN'").fetchone()[0],0)

    def test_official_alias_recovers_highgrade_and_enriches_existing_contact(self):
        calls=[]
        provider_payload=[]
        def fetch(url):
            calls.append(url)
            if url.startswith("https://highgrade.in/"):
                return HIGHGRADE
            raise ValueError("unrelated")
        result=P._run_one(
            self.conn,search_fn=lambda query,limit:[],
            fetch_fn=fetch,provider_fn=lambda context:(
                provider_payload.append(context) or {"contacts":[]}),
            current="2026-11-23 10:00:00")
        self.assertEqual(result["action"],"done_no_buyer",result)
        self.assertEqual(result["existing_contacts_enriched"],1,result)
        self.assertEqual(provider_payload[0]["customer_id"],"CUS-SYN")
        self.assertEqual(provider_payload[0]["public_company"]["name"],
                         "High Grade Industries")
        self.assertTrue(any(u.startswith("https://highgrade.in/")
                            for u in calls))
        # No silent mass correction of the production customer name.
        self.assertEqual(self.conn.execute(
            "SELECT name FROM customers WHERE id='CUS-SYN'"
        ).fetchone()[0],"ao-168")
        contact=dict(self.conn.execute(
            "SELECT name,role,role_class,verify_result,email_mx,notes "
            "FROM contacts WHERE id='CON-SYN'").fetchone())
        self.assertEqual(contact["name"],"Ishan Singh Kohli")
        self.assertEqual(contact["role"],"Business Director")
        self.assertEqual(contact["role_class"],"管理层")
        self.assertEqual(contact["verify_result"],"待核验")
        self.assertIsNone(contact["email_mx"])
        self.assertIn("官方页面新线索",contact["notes"])
        self.assertTrue(result["identity_source"]["customer_record_changed"] is False)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_bold_association_name_only_leads_persist_without_email(self):
        self.conn.execute(
            "UPDATE customers SET name='Bold Vision',domain='boldvision.com.my' "
            "WHERE id='CUS-SYN'")
        source="https://industry-association.org/bold-vision"
        context={"customer_id":"CUS-SYN","existing_source_urls":[source],
                 "known_contacts":[]}
        result=P.investigate(
            {"name":"Bold Vision","domain":"boldvision.com.my","country":"Malaysia"},
            search_fn=lambda *_:[],
            fetch_fn=lambda url: BOLD if url==source else "",
            provider_fn=lambda *_:{"contacts":[]},
            research_context=context)
        self.assertEqual(sorted(x["name"] for x in result["findings"]),
                         ["Jimmy Chuah","Joseph Loh"])
        self.assertTrue(all(x["email"] is None for x in result["findings"]))
        stored=P.persist(self.conn,{"id":"CUS-SYN","domain":"boldvision.com.my"},
                         result)
        self.assertEqual(len(stored["created"]),2)
        for row in self.conn.execute(
                "SELECT name,email,verify_result,role_class FROM contacts "
                "WHERE customer_id='CUS-SYN' AND id!='CON-SYN'"):
            self.assertIsNone(row["email"])
            self.assertEqual(row["verify_result"],"待核验")
            self.assertIn(row["role_class"],("管理层","商务"))

    def test_evergreen_rd_profile_is_fetched_and_retained_without_email(self):
        customer={"name":"Evergreen Color Industrial Company",
                  "domain":"evergreencolor.com","country":"Saudi Arabia"}
        url="https://business-profiles.org/profile/evergreen-rd"
        result=P.investigate(
            customer,search_fn=lambda *_:[{
                "title":"Evergreen Color Industrial Company R&D",
                "description":EVERGREEN,"url":url}],
            fetch_fn=lambda target:EVERGREEN if target==url else "",
            provider_fn=lambda *_:{"contacts":[]})
        self.assertEqual(len(result["findings"]),1,result)
        self.assertEqual(result["findings"][0]["name"],"Mohammad Safeek")
        self.assertEqual(result["findings"][0]["role_class"],"技术研发")
        self.assertTrue(result["findings"][0]["fetched"])
        self.assertIsNone(result["findings"][0]["email"])

    def test_provider_receives_compact_known_leads_with_customer_audit_id(self):
        customer=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-SYN'").fetchone())
        context=C.compact_context(self.conn,customer)
        self.assertEqual(context["known_contacts"][0]["email"],
                         "ishan@highgrade.in")
        self.assertTrue(context["known_contacts"][0]["uncertainty"])
        self.assertFalse(context["email_approval_authorized"])
        self.assertLess(len(json.dumps(context)),7000)
        provider_context=[]
        expected={"name":"High Grade Industries","domain":"highgrade.in",
                  "country":"India","id":"CUS-SYN"}
        P.investigate(
            expected,search_fn=lambda *_:[],
            fetch_fn=lambda *_:"", research_context=context,
            provider_fn=lambda payload:(
                provider_context.append(payload) or {"contacts":[]}))
        self.assertEqual(provider_context[0]["customer_id"],"CUS-SYN")
        self.assertEqual(provider_context[0]["known_contacts"][0]["email"],
                         "ishan@highgrade.in")
        self.assertEqual(provider_context[0]["research_objective"].find(
            "technical")>=0,True)

    def test_ai_source_keeps_non_english_job_without_position_keyword_gate(self):
        customer={"name":"Synthetic Anatolia Polymers",
                  "domain":"synthetic-anatolia.com","country":"Türkiye"}
        url="https://industry-business-directory.org/company/anatolia"
        body=("Synthetic Anatolia Polymers — "
              "Ayşe Demir Satın Alma Müdürü. Direct business contacts.")
        row={"name":"Ayşe Demir","job_title":"Satın Alma Müdürü",
             "email":"","source_url":url}
        lead=P._independently_supported_ai_person(body,customer,url,row)
        self.assertIsNotNone(lead)
        self.assertEqual(lead["name"],"Ayşe Demir")
        self.assertIsNone(lead["email"])
        self.assertTrue(lead["fetched"])
        self.assertEqual(lead["role"],"Satın Alma Müdürü")
        not_real=P._independently_supported_ai_person(
            "Synthetic Anatolia Polymers — Mr Other Director.",
            customer,url,row)
        self.assertIsNone(not_real)
        # Prevent merging unrelated corporate emails with a sourced person.
        fake_mail={**row,"email":"ayse.demir@synthetic-anatolia.com"}
        sourced_without_mail=P._independently_supported_ai_person(
            body,customer,url,fake_mail)
        self.assertIsNotNone(sourced_without_mail)
        self.assertEqual(sourced_without_mail["name"],"Ayşe Demir")
        self.assertIsNone(sourced_without_mail["email"])

    def test_shared_sales_in_adjacent_title_is_not_personal_email(self):
        lead=P._extract(
            "Bold Vision Sdn Bhd. Jimmy Chuah Sales & Marketing Manager "
            "sales@boldvision.com.my",
            {"name":"Bold Vision","domain":"boldvision.com.my"},
            "https://boldvision.com.my/team",
            "first_party",fetched=True)
        names=[x for x in lead if x.get("name")=="Jimmy Chuah"]
        self.assertEqual(len(names),1,lead)
        self.assertIsNone(names[0]["email"])

    def test_ineligible_or_malformed_proposed_mail_preserves_sourced_person(self):
        customer={"name":"Synthetic Buyer","domain":"example.org"}
        url="https://example.org/team"
        source="Synthetic Buyer. Dana Person Procurement Manager. HR hr@example.org."
        for email in ("hr@example.org","malformed-address","sales@example.org"):
            with self.subTest(email=email):
                person=P._independently_supported_ai_person(source,customer,url,
                    {"name":"Dana Person","job_title":"Procurement Manager","email":email})
                self.assertIsNotNone(person)
                self.assertEqual(person["name"],"Dana Person")
                self.assertIsNone(person["email"])

    def test_urgent_review_gets_next_day_quota_before_afternoon_retry(self):
        import lanjing_generic_recipient_review as G
        P.ensure_schema(self.conn)
        G.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,status,
               approval_status,review_held_at,created_at,updated_at)
               VALUES('EML-SYN','CUS-SYN','sales@highgrade.in',
                       'awaiting_approval','awaiting_approval','2026-11-23 18:00:00',
                       '2026-11-23','2026-11-23')""")
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
                customer_id,version,status,attempt_count,next_due_at,
                created_at,updated_at)
               VALUES('CUS-SYN',?,'deferred',5,'2026-11-24 17:45:00',
                      '2026-11-23','2026-11-23')""",(P.VERSION,))
        self.conn.execute(
               """INSERT INTO lanjing_generic_draft_reviews(
                email_id,customer_id,started_at,deadline_date,state,
                held_at,research_attempts,updated_at)
                VALUES('EML-SYN','CUS-SYN','2026-11-23',
                       '2026-11-26','research','2026-11-23 18:00:00',
                       0,'2026-11-23')""")
        self.assertIsNone(P._next_customer(
            self.conn,'2026-11-23 23:55:00'))
        due=P._next_customer(self.conn,'2026-11-24 00:10:00')
        self.assertEqual(due["id"],"CUS-SYN")

    def test_official_rd_person_mx_verification_can_reach_new_draft_review(self):
        import lanjing_generic_recipient_review as G
        G.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,to_addr,status,
               approval_status,created_at,updated_at)
               VALUES('EML-SYN','CUS-SYN','info@highgrade.in',
                      'awaiting_approval','awaiting_approval',
                      '2026-11-23','2026-11-23')""")
        self.conn.execute(
            """INSERT INTO lanjing_generic_draft_reviews(
                email_id,customer_id,started_at,deadline_date,state,updated_at)
               VALUES('EML-SYN','CUS-SYN','2026-11-23','2026-11-26',
                      'research','2026-11-23')""")
        self.conn.execute(
            """INSERT INTO contacts(
                id,customer_id,name,role,role_class,email,source,
                notes,verify_result,is_do_not_send)
               VALUES('CON-RD','CUS-SYN','Lina Perez','R&D Manager','技术研发',
                      'lina@highgrade.in',?,
                      '证据等级：已读取源页面','待核验',0)""",
            (P.SOURCE_PREFIX+"https://highgrade.in/team",))
        result=P.verify_pending_named_for_generic_review(
            self.conn,limit=2,
            fetch_fn=lambda url,company:(
                "High Grade Industries Pvt Ltd. "
                "Lina Perez R&D Manager lina@highgrade.in"),
            check_fn=lambda email,check_mx=True:
                {"result":"通过","mx_status":"ok"})
        self.assertEqual(result["verified"],1)
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-RD'").fetchone())
        self.assertTrue(G._confirmed_current_named(contact))
        self.assertEqual(
            G.evaluate(self.conn,"CUS-SYN","info@highgrade.in")
                ["decision"],"review_named_replacement")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox WHERE status='awaiting_approval'"
        ).fetchone()[0],1)

    def test_poisoned_keyless_search_ends_early_and_preserves_unopened_only_as_hint(self):
        from unittest.mock import patch
        customer={"name":"Evergreen Color Industrial Company",
                  "domain":"evergreencolor.com","country":"Saudi Arabia"}
        url="https://people.bayt.com/mohammad-safeek-52241131/"
        search_calls=[]
        def poisoned(query,limit,**kwargs):
            search_calls.append(query)
            return [{"title":"Muhammad - Wikipedia",
                     "description":"History of Muhammad",
                     "url":"https://en.wikipedia.org/wiki/Muhammad"}]
        provider_calls=[]
        def ai(payload):
            provider_calls.append(payload)
            return {"contacts":[{
                "name":"Mohammad Safeek","job_title":"R&D Manager",
                "email":"","source_url":url,
                "evidence_excerpt":(
                    "Mohammad Safeek R&D Manager. "
                    "Evergreen Color Industrial Company Riyadh, Saudi Arabia"),
            }]}
        context={"customer_id":"CUS-SYN",
                 "known_contacts":[],"existing_source_urls":[]}
        with patch.object(P.SEARCH,"search",side_effect=poisoned):
            result=P.investigate(
                customer,fetch_fn=lambda url:(
                    (_ for _ in ()).throw(ValueError("simulated_403"))),
                provider_fn=ai,research_context=context)
        self.assertEqual(len(search_calls),2)
        self.assertEqual(len([x for x in result["coverage"] if
            x["status"]=="skipped_unreliable_search_backend"]),4)
        self.assertEqual(result["findings"],[])
        self.assertEqual(result["research_metrics"]["unopened_named_research_hints"],1)
        self.assertTrue(result["research_metrics"]["keyless_search_degraded"])
        weak=result["coverage"][-1]["unopened_research_hints"][0]
        self.assertEqual(weak["name"],"Mohammad Safeek")
        self.assertFalse(weak["source_opened"])
        self.assertFalse(weak["may_create_outreach"])
        self.assertEqual(provider_calls[0]["customer_id"],"CUS-SYN")

        # Reuse source trail NEXT attempt without promoting it to contact
        # evidence or a sendable target.
        P.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,queries_json,created_at,updated_at)
               VALUES('CUS-SYN','test','retry',?,'2026-11-23','2026-11-23')""",
            (json.dumps(result["coverage"]),))
        cached=C.compact_context(
            self.conn,dict(self.conn.execute(
                "SELECT * FROM customers WHERE id='CUS-SYN'").fetchone()))
        self.assertEqual(len(cached["prior_unopened_leads"]),1)
        self.assertEqual(cached["prior_unopened_leads"][0]["name"],
                         "Mohammad Safeek")
        self.assertFalse(cached["prior_unopened_leads"][0]["may_create_outreach"])

    def test_ai_receives_real_first_party_sources_not_only_counts(self):
        context={"customer_id":"CUS-SYN",
                 "known_contacts":[],"existing_source_urls":[]}
        captured=[]
        P.investigate(
            {"name":"Highgrade Industries","domain":"highgrade.in",
             "country":"India"},
            search_fn=lambda *_:[],
            fetch_fn=lambda url:(
                "Highgrade Industries. "
                "Mr ISHAN SINGH KOHLI Business Director."),
            provider_fn=lambda payload:(
                captured.append(payload) or {"contacts":[]}),
            research_context=context)
        self.assertTrue(captured)
        leads=captured[0]["original_source_leads"]
        self.assertTrue(any(x["name"]=="Ishan Singh Kohli" for x in leads))
        self.assertTrue(all(x["current_employment_confirmed"] is False
                            for x in leads))

    def test_real_original_role_overrides_model_translation_without_guessing_email(self):
        customer={"name":"High Grade Industries (I) Pvt Ltd",
                  "domain":"highgrade.in","country":"India"}
        text=("High Grade Industries (I) Pvt Ltd. "
              "Mr. ISHAN SINGH KOHLI Business Director.")
        proposed={"name":"ISHAN SINGH KOHLI","job_title":"业务董事",
                  "email":"ishan@highgrade.in"}
        person=P._independently_supported_ai_person(
            text,customer,"https://highgrade.in/about-us/",proposed)
        self.assertIsNotNone(person)
        self.assertEqual(person["role"],"Business Director")
        self.assertEqual(person["name"],"ISHAN SINGH KOHLI")
        self.assertIsNone(person["email"])
        # Separate official email source still needs independent person-mailbox
        # association verification and cannot be silently promoted.
        self.assertTrue(person["fetched"])

    def test_unopened_model_professional_leads_preserved_not_promoted(self):
        customer={"name":"Evergreen Color Industrial Company",
                  "domain":"evergreencolor.com","country":"Saudi Arabia"}
        report={"contacts":[
            {"name":"Mohammad Safeek","job_title":"R&D Manager",
             "email":"","source_url":
             "https://people.bayt.com/mohammad-safeek-52241131/",
             "evidence_excerpt":(
                 "mohammad safeek R&D Manager. Evergreen Color Industrial Company")},
            {"name":"Engr Maaz Siddiqui","job_title":"",
             "email":"","source_url":
             "https://sa.linkedin.com/company/evergreen-color-industrial-company",
             "evidence_excerpt":(
                 "Engr Maaz Siddiqui employee at Evergreen Color Industrial Company")},
            {"name":"Someone Else","job_title":"Buyer",
             "email":"","source_url":"https://unrelated-catalog.com/person",
             "evidence_excerpt":"Someone Else Buyer at Other Polymers"},
        ]}
        result=P.investigate(
            customer,search_fn=lambda *_:[],
            fetch_fn=lambda _:(_ for _ in ()).throw(ValueError("403_blocked")),
            provider_fn=lambda _:report,research_context={
                "customer_id":"CUS-SYN","known_contacts":[],
                "existing_source_urls":[]})
        self.assertEqual(result["findings"],[])
        weak=result["coverage"][-1]["unopened_research_hints"]
        self.assertEqual({r["name"] for r in weak},
                         {"Mohammad Safeek","Engr Maaz Siddiqui"})
        self.assertTrue(all(r["may_create_outreach"] is False for r in weak))
        self.assertTrue(all(r["mailbox_verified"] is False for r in weak))

    def test_official_historical_founder_is_original_sourced_not_current_buyer(self):
        body=("Evergreen color industrial company was established in 2024 by "
              "Mr. Sheikh Firdous Ahmed Chandiwala and his team, "
              "starting from scratch.")
        company={"name":"Evergreen Color Industrial Company",
                 "domain":"evergreencolor.com"}
        first=P._extract(body,company,"https://evergreencolor.com/",
                         "official",fetched=True)
        self.assertEqual(len(first),1)
        self.assertEqual(first[0]["name"],"Sheikh Firdous Ahmed Chandiwala")
        self.assertIn("historical",first[0]["publication_status"])
        self.assertIsNone(first[0]["email"])
        self.assertEqual(P._extract(
            body,company,"https://unrelated-provider.example/description",
            "third_party",fetched=True),[])

    def test_case_variant_ai_name_does_not_duplicate_original_source_person(self):
        original=("High Grade Industries (I) Pvt Ltd. "
                  "Mr. ISHAN SINGH KOHLI Business Director.")
        report={"contacts":[{
            "name":"ISHAN SINGH KOHLI","job_title":"业务董事",
            "email":"ishan@highgrade.in",
            "source_url":"https://highgrade.in/about-us/",
            "evidence_excerpt":original,
        }]}
        result=P.investigate(
            {"name":"High Grade Industries (I) Pvt Ltd",
             "domain":"highgrade.in","country":"India"},
            search_fn=lambda *_:[],
            fetch_fn=lambda url:original if "about-us" in url else "",
            provider_fn=lambda _:report,
            research_context={"customer_id":"CUS-SYN",
                              "existing_source_urls":[
                                  "https://highgrade.in/about-us/"],
                              "known_contacts":[]})
        names=[x["name"] for x in result["findings"] if x.get("name")]
        self.assertEqual(sum(n.casefold()=="ishan singh kohli" for n in names),1)
        self.assertFalse(any(x.get("email")=="ishan@highgrade.in"
                             for x in result["findings"]))

    def test_every_provider_named_candidate_is_audited_and_survives_retry(self):
        import lanjing_contact_research_context as CTX
        company={"name":"Evergreen Color Industrial Company",
                 "domain":"evergreencolor.com","country":"Saudi Arabia"}
        rows=[
            {"name":"Mohammad Safeek","job_title":"R&D Manager",
             "email":"","source_url":"https://people.bayt.com/mohammad-safeek/",
             "evidence_excerpt":(
                "Mohammad Safeek R&D Manager at Evergreen Color Industrial Company")},
            {"name":"Engr Maaz Siddiqui","job_title":"",
             "email":"","source_url":"https://sa.linkedin.com/company/evergreen-color-industrial-company",
             "evidence_excerpt":(
                 "Engr Maaz Siddiqui employee Evergreen Color Industrial Company")},
            {"name":"Off Topic Person","job_title":"Buyer",
             "email":"offtopic@example.org",
             "source_url":"https://unrelated-catalog.org/other",
             "evidence_excerpt":"Off Topic Person buyer at unrelated other business"},
            {"name":"Bad URL Candidate","job_title":"R&D",
             "email":"","source_url":"http://127.0.0.1/local",
             "evidence_excerpt":"Bad URL Candidate at Evergreen Color"},
        ]
        out=P.investigate(
            company,search_fn=lambda *_:[],
            fetch_fn=lambda _:(_ for _ in ()).throw(ValueError("blocked")),
            provider_fn=lambda _:{"contacts":rows},
            research_context={"customer_id":"CUS-SYN",
                              "known_contacts":[],"existing_source_urls":[]})
        step=out["coverage"][-1]
        self.assertEqual(len(step["candidate_dispositions"]),4)
        grades={x["name"]:x["disposition"]
                for x in step["candidate_dispositions"]}
        self.assertEqual(grades["Mohammad Safeek"],"research_hint_unverified")
        self.assertEqual(grades["Engr Maaz Siddiqui"],"research_hint_unverified")
        self.assertEqual(grades["Off Topic Person"],"audit_only_unattributed")
        self.assertEqual(grades["Bad URL Candidate"],"rejected_invalid_source_url")
        # The second research attempt can be deferred without losing the
        # previous AI clues or diagnostic reasons in the durable ledger.
        retained=P._merge_research_lead_audit(None,out["coverage"],out["findings"])
        retry=P._merge_research_lead_audit(
            json.dumps(retained),[{"category":"first_party_or_known_sources",
                                   "status":"unavailable"}],[])
        self.assertEqual(retry[-1]["candidate_total"],4)
        self.assertEqual(len(retry[-1]["unopened_research_hints"]),2)
        self.assertEqual(
            {x["name"] for x in retry[-1]["candidate_dispositions"]},
            {x["name"] for x in rows})
        P.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,queries_json,created_at,updated_at)
               VALUES('CUS-SYN','test','deferred',?,
                      '2026-11-23','2026-11-23')""",
            (json.dumps(retry),))
        ctx=CTX.compact_context(
            self.conn,dict(self.conn.execute(
                "SELECT * FROM customers WHERE id='CUS-SYN'").fetchone()))
        self.assertEqual({x["name"] for x in ctx["prior_unopened_leads"]},
                         {"Mohammad Safeek","Engr Maaz Siddiqui"})
        self.assertTrue(all(x["may_create_outreach"] is False
                            for x in ctx["prior_unopened_leads"]))

    def test_pre_upgrade_weak_named_hints_survive_first_new_version_retry(self):
        older=[{"category":"ai_live_public_source",
                "status":"completed",
                "unopened_research_hints":[
                    {"name":"Old Evidence Person","reported_role":"R&D Manager",
                     "source_url":"https://public-career.example.org/old-person",
                     "evidence_grade":"model_citation_unopened",
                     "may_create_outreach":False}]}]
        merged=P._merge_research_lead_audit(
            json.dumps(older),
            [{"category":"first_party_or_known_sources","status":"unavailable"}],
            [])
        self.assertEqual(merged[-1]["candidate_total"],1)
        self.assertEqual(merged[-1]["unopened_research_hints"][0]["name"],
                         "Old Evidence Person")
        self.assertFalse(
            merged[-1]["unopened_research_hints"][0]["may_create_outreach"])

    def test_all_model_persons_beyond_first_twelve_remain_in_audit(self):
        company={"name":"Synthetic Polymers Ltd",
                 "domain":"synthetic-polymers.com","country":"India"}
        people=[{
            "name":f"Alice Person {i}","job_title":"R&D Manager","email":"",
            "source_url":f"https://public-professionals.org/person-{i}",
            "evidence_excerpt":(
                f"Alice Person {i} R&D Manager at Synthetic Polymers Ltd"),
        } for i in range(15)]
        result=P.investigate(
            company,search_fn=lambda *_:[],
            fetch_fn=lambda _:(_ for _ in ()).throw(ValueError("blocked")),
            provider_fn=lambda _:{"contacts":people},
            research_context={"customer_id":"CUS-SYN",
                              "known_contacts":[],"existing_source_urls":[]})
        step=result["coverage"][-1]
        self.assertEqual(len(step["candidate_dispositions"]),15)
        self.assertEqual(len(step["unopened_research_hints"]),12)
        self.assertTrue(all(
            entry["may_create_outreach"] is False
            for entry in step["candidate_dispositions"]))
        merged=P._merge_research_lead_audit(
            None,result["coverage"],result["findings"])
        self.assertEqual(merged[-1]["candidate_total"],15)
        self.assertEqual(len(merged[-1]["unopened_research_hints"]),15)
        self.assertEqual(result["findings"],[])

    def test_cancelled_review_cannot_reopen_not_due_research(self):
        """Production regression: cancelled review caused 12 calls to 1 client."""
        import lanjing_generic_recipient_review as G
        G.ensure_schema(self.conn)
        self.conn.execute(
            """UPDATE customers SET name='Synthetic Factory',
               domain='synthetic-factory.example',status='待开发'
               WHERE id='CUS-SYN'""")
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,to_addr,status,approval_status,
               review_held_at,created_at,updated_at)
               VALUES('EML-SYN-CANCELLED','CUS-SYN',
               'sales@synthetic-factory.example','cancelled','revoked',
               '2026-11-24 10:00:00','2026-11-24','2026-11-24')""")
        self.conn.execute(
            """INSERT INTO lanjing_generic_draft_reviews(
               email_id,customer_id,started_at,deadline_date,state,
               held_at,research_attempts,updated_at)
               VALUES('EML-SYN-CANCELLED','CUS-SYN',
               '2026-11-24','2026-11-27','research',
               '2026-11-24 10:00:00',0,'2026-11-24')""")
        P.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,attempt_count,next_due_at,
               created_at,updated_at)
               VALUES('CUS-SYN',?,'done_no_buyer',14,
               '2026-12-25 00:00:00','2026-11-25','2026-11-25 00:09:00')""",
            (P.VERSION,))
        self.conn.commit()
        self.assertIsNone(P._next_customer(self.conn,'2026-11-25 00:20:00'))
        # Even if the old email is still awaiting approval, a completed
        # no-buyer check is NOT due again until next_due_at.
        self.conn.execute(
            """UPDATE email_outbox SET status='awaiting_approval',
               approval_status='awaiting_approval'
               WHERE id='EML-SYN-CANCELLED'""")
        self.conn.commit()
        self.assertIsNone(P._next_customer(self.conn,'2026-11-25 00:20:00'))

    def test_two_new_ai_researches_per_customer_per_day_fairness(self):
        import lanjing_generic_recipient_review as G
        G.ensure_schema(self.conn)
        # The shared db.init_db fixture predates receipt_source: use the
        # migrated provider-audit shape for this specific quota test.
        if "receipt_source" not in {
                r["name"] for r in self.conn.execute(
                    "PRAGMA table_info(provider_call_audit)")}:
            self.conn.execute(
                "ALTER TABLE provider_call_audit ADD COLUMN receipt_source TEXT")
        self.conn.execute(
            """UPDATE customers SET name='Synthetic Factory',
               domain='synthetic-factory.example',status='待开发'
               WHERE id='CUS-SYN'""")
        P.ensure_schema(self.conn)
        for minute in (1,9):
            self.conn.execute(
                """INSERT INTO provider_call_audit(
                   id,task_name,customer_id,started_at,receipt_source,
                   status,created_at,prompt_version,provider_mode,
                   skill_routing_version)
                   VALUES (?,?,?,?,?,'completed','2026-11-25',
                           'synthetic-test','codex','test-routing')""",
                (f'PCA-SYN-{minute}',
                 'discover_procurement_contacts_v1','CUS-SYN',
                 f'2026-11-25 00:{minute:02d}:00','new_codex_execution'))
        self.conn.commit()
        self.assertIsNone(P._next_customer(self.conn,'2026-11-25 01:00:00'))
        # Next date may schedule normal eligible research; the global
        # account budget remains separate.
        selected=P._next_customer(self.conn,'2026-11-26 01:00:00')
        self.assertEqual(selected['id'],'CUS-SYN')

    def test_held_review_can_get_one_due_recheck_not_infinite_priority(self):
        import lanjing_generic_recipient_review as G
        G.ensure_schema(self.conn)
        self.conn.execute(
            """UPDATE customers SET name='Synthetic Factory',
               domain='synthetic-factory.example',status='待开发'
               WHERE id='CUS-SYN'""")
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,to_addr,status,approval_status,
               review_held_at,created_at,updated_at)
               VALUES('EML-SYN-HELD','CUS-SYN',
               'info@synthetic-factory.example','awaiting_approval',
               'awaiting_approval','2026-11-24 10:00:00',
               '2026-11-24','2026-11-24')""")
        self.conn.execute(
            """INSERT INTO lanjing_generic_draft_reviews(
               email_id,customer_id,started_at,deadline_date,state,
               held_at,research_attempts,updated_at)
               VALUES('EML-SYN-HELD','CUS-SYN',
               '2026-11-24','2026-11-27','research',
               '2026-11-24 10:00:00',0,'2026-11-24')""")
        P.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO crm_procurement_research(
               customer_id,version,status,attempt_count,next_due_at,
               created_at,updated_at)
               VALUES('CUS-SYN',?,'done_no_buyer',3,
               '2026-12-25 00:00:00','2026-11-20','2026-11-22 08:00:00')""",
            (P.VERSION,))
        self.conn.commit()
        self.assertEqual(
            P._next_customer(self.conn,'2026-11-25 00:20:00')['id'],'CUS-SYN')
        self.conn.execute(
            """UPDATE crm_procurement_research
               SET updated_at='2026-11-25 00:20:01'
               WHERE customer_id='CUS-SYN'""")
        self.conn.commit()
        self.assertIsNone(P._next_customer(self.conn,'2026-11-25 00:30:00'))

    def test_named_verification_failure_does_not_starve_next_valid_person(self):
        import lanjing_generic_recipient_review as G
        G.ensure_schema(self.conn)
        self.conn.execute(
            """INSERT INTO email_outbox(
               id,customer_id,to_addr,status,approval_status,created_at,updated_at)
               VALUES('EML-RECHECK','CUS-SYN','sales@highgrade.in',
               'awaiting_approval','awaiting_approval','2026-11-23','2026-11-23')""")
        self.conn.execute(
            """INSERT INTO lanjing_generic_draft_reviews(
               email_id,customer_id,started_at,deadline_date,state,updated_at)
               VALUES('EML-RECHECK','CUS-SYN','2026-11-23',
               '2026-11-26','research','2026-11-23')""")
        self.conn.execute(
            """INSERT INTO contacts(
               id,customer_id,name,role,role_class,email,source,notes,
               verify_result,is_do_not_send)
               VALUES('CON-A-FAKE','CUS-SYN','Alice Foo',
               'Procurement Manager','采购','alice@highgrade.in',?,
               '证据等级：已读取源页面','待核验',0)""",
            (P.SOURCE_PREFIX+"https://highgrade.in/team",))
        self.conn.execute(
            """INSERT INTO contacts(
               id,customer_id,name,role,role_class,email,source,notes,
               verify_result,is_do_not_send)
               VALUES('CON-B-GOOD','CUS-SYN','Ben Jones',
               'Procurement Manager','采购','ben@highgrade.in',?,
               '证据等级：已读取源页面','待核验',0)""",
            (P.SOURCE_PREFIX+"https://highgrade.in/team",))
        self.conn.commit()
        seen=[]
        def read(url,company):
            seen.append((url,company))
            # Original independently verifies Ben, NOT model-claimed Alice.
            return ("High Grade Industries (I) Pvt Ltd. "
                    "Ben Jones Procurement Manager ben@highgrade.in")
        check=lambda email,check_mx=True:{"result":"通过","mx_status":"ok"}
        first=P.verify_pending_named_for_generic_review(
            self.conn,fetch_fn=read,check_fn=check,limit=1)
        self.assertEqual(first["verified"],0)
        self.assertEqual(first["recheck_deferred"],1)
        second=P.verify_pending_named_for_generic_review(
            self.conn,fetch_fn=read,check_fn=check,limit=1)
        self.assertEqual(second["skipped_same_day"],1)
        self.assertEqual(second["verified"],1)
        self.assertEqual(len(seen),2)
        self.assertEqual(self.conn.execute(
            "SELECT verify_result FROM contacts WHERE id='CON-A-FAKE'"
        ).fetchone()[0],"待核验")
        self.assertEqual(self.conn.execute(
            "SELECT verify_result FROM contacts WHERE id='CON-B-GOOD'"
        ).fetchone()[0],"通过")

    def test_name_only_original_does_not_mark_deferred_buyer_research_done(self):
        self.conn.execute(
            "UPDATE customers SET name='Bold Vision',domain='boldvision.com.my' "
            "WHERE id='CUS-SYN'")
        self.conn.commit()
        source={
            "name":"Joseph Loh","role":"Managing Director","role_class":"管理层",
            "email":None,
            "source_url":"https://www.mpmadirectory.org.my/members/bold-vision-sdn-bhd",
            "excerpt":"Bold Vision Sdn Bhd Chief Executive Joseph Loh Managing Director",
            "fetched":True,"company_association":"identity_unverified",
            "category":"association_roster",
        }
        report={
            "coverage":[{"category":"first_party_or_known_sources",
                         "status":"fetched","matching_sources":1,
                         "results":1,"source_urls":[]}],
            "findings":[source],
            "sources_checked":["first_party_or_known_sources"],
            "ai_fallback_status":"daily_budget_deferred",
        }
        with mock.patch.object(P,"investigate",return_value=report):
            result=P._run_one(
                self.conn,current="2026-11-23 11:00:00")
        self.assertEqual(result["action"],"deferred",result)
        saved=self.conn.execute(
            "SELECT status FROM crm_procurement_research "
            "WHERE customer_id='CUS-SYN'").fetchone()
        self.assertEqual(saved["status"],"deferred")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_reused_provider_receipt_does_not_spend_new_model_daily_slot(self):
        # The CRM-local 12/day budget is NOT the five-hour/weekly account UI.
        # Cache/replay reuse must not be mistaken for a new model execution.
        budgetdb=sqlite3.connect(":memory:")
        budgetdb.row_factory=sqlite3.Row
        self.addCleanup(budgetdb.close)
        budgetdb.execute(
            """CREATE TABLE provider_call_audit(
               task_name TEXT,started_at TEXT,receipt_source TEXT)""")
        for i in range(11):
            budgetdb.execute(
                """INSERT INTO provider_call_audit(
                   task_name,started_at,receipt_source) VALUES (?,?,?)""",
                ("discover_procurement_contacts_v1",
                 f"2026-11-23 08:{i:02d}:00","new_codex_execution"))
        budgetdb.execute(
            """INSERT INTO provider_call_audit(
               task_name,started_at,receipt_source) VALUES (?,?,?)""",
            ("discover_procurement_contacts_v1",
             "2026-11-23 08:13:00","cached"))
        allowed=P._provider_research_budget(budgetdb,"2026-11-23 21:09:55")
        self.assertEqual(allowed["new_or_uncertain_calls"],11)
        self.assertEqual(allowed["proven_receipt_reuses"],1)
        self.assertTrue(allowed["eligible"])
        budgetdb.execute(
            """INSERT INTO provider_call_audit(
               task_name,started_at,receipt_source) VALUES (?,?,?)""",
            ("discover_procurement_contacts_v1",
             "2026-11-23 08:15:00","new_codex_execution"))
        exhausted=P._provider_research_budget(budgetdb,"2026-11-23 21:09:55")
        self.assertEqual(exhausted["new_or_uncertain_calls"],12)
        self.assertFalse(exhausted["eligible"])
        self.assertTrue(P._provider_research_budget(
            budgetdb,"2026-11-24 00:01:00")["eligible"])

    def test_unknown_or_failed_provider_receipt_counts_conservatively(self):
        budgetdb=sqlite3.connect(":memory:")
        budgetdb.row_factory=sqlite3.Row
        self.addCleanup(budgetdb.close)
        budgetdb.execute(
            """CREATE TABLE provider_call_audit(
               task_name TEXT,started_at TEXT,receipt_source TEXT)""")
        for source in ("",None,"provider_call_failed",
                       "verified_prior_provider_receipt_replay",
                       "deduplicated_no_call"):
            budgetdb.execute(
                """INSERT INTO provider_call_audit(
                   task_name,started_at,receipt_source) VALUES (?,?,?)""",
                ("discover_procurement_contacts_v1",
                 "2026-11-23 08:00:00",source))
        row=P._provider_research_budget(budgetdb,"2026-11-23 23:00:00")
        self.assertEqual(row["new_or_uncertain_calls"],3)
        self.assertEqual(row["proven_receipt_reuses"],2)

    def test_procurement_context_maps_customer_id_into_provider_audit(self):
        import email_ai_provider as AI
        context={"customer_id":"CUS-SYN",
                 "public_company":{"name":"Synthetic Polymer",
                                   "domain":"synthetic-polymer.example"},
                 "known_contacts":[]}
        self.assertEqual(AI._audit_refs(context)["customer_id"],"CUS-SYN")

    def test_bilingual_parenthetical_and_slash_job_titles_match_literal_window(self):
        customer={"name":"Aditya Polyspin Pvt. Ltd. (Aditya Group)",
                  "domain":"adityagroupraj.com","country":"India"}
        text=("Aditya Group Ajmer. Mr. Ranjeet Kumar Pandey Director Age: 57 years "
              "Diploma in Production Technology.")
        proposed={"name":"Ranjeet Kumar Pandey",
                  "job_title":"Director（生产技术与塑料加工方向董事；无公开个人邮箱）",
                  "email":""}
        person=P._independently_supported_ai_person(
            text,customer,"https://adityagroupraj.com/pages/about",proposed)
        self.assertIsNotNone(person)
        self.assertEqual(person["role"],"Director")
        self.assertEqual(person["role_class"],"管理层")

        text_ceo="Anuman Engineering Industries. Mr. Manish Maheshwari CEO Kolkata."
        proposed_ceo={"name":"Manish Maheshwari","job_title":"CEO / Promoter","email":""}
        person_ceo=P._independently_supported_ai_person(
            text_ceo,{"name":"Anuman Engineering Industries","domain":"anuman.co"},
            "https://anuman.co/about-us.php",proposed_ceo)
        self.assertIsNotNone(person_ceo)
        self.assertEqual(person_ceo["role"],"CEO")

    def test_neon_gateway_fallback_fetches_external_urls_and_reports_source_opened(self):
        customer={"name":"Eurotec Engineering Plastics",
                  "domain":"eurotec-ep.com","country":"Turkey"}
        li_url="https://www.linkedin.com/in/umutcan-ozkan/"
        unconfirmed_url="https://eurotec-ep.com/about"
        report={
            "_provider_audit":{"provider_profile_id":"antigravity-neon","result_receipt_id":"a"*20,"new_provider_call":True},
            "contacts":[
                {"name":"Umutcan Ozkan","job_title":"Head of Raw Material Purchasing",
                 "email":"","source_url":li_url,
                 "evidence_excerpt":"Umutcan Ozkan Head of Raw Material Purchasing at Eurotec Engineering Plastics"},
                {"name":"Selin Arican","job_title":"Nonexistent Title",
                 "email":"","source_url":unconfirmed_url,
                 "evidence_excerpt":"Selin Arican at Eurotec Engineering Plastics"},
            ],
        }
        fake_receipt={
            "originals":[{"url":unconfirmed_url,"final_url":unconfirmed_url,"excerpt":"Eurotec Engineering Plastics official page without Selin title."}],
            "read_attempts":1,"search_attempts":1,"reads":1,
        }
        fetched_urls=[]
        def fake_fetch(url):
            fetched_urls.append(url)
            if url==li_url:
                return "Eurotec Engineering Plastics profile: Umutcan Ozkan Head of Raw Material Purchasing"
            return "Eurotec Engineering Plastics homepage"

        fake_plan=type("FakePlan",(),{
            "request":type("Req",(),{"business_schema":"procurement-public-sources-v1"})(),
            "validate_input":lambda *a,**k:None,
            "opened_originals":lambda *a,**k:{},
        })()
        from unittest.mock import patch
        import agent_research_entrypoints as ENTRY
        import antigravity_business_runtime as ABR
        with patch.object(ENTRY,"active_plan",return_value=fake_plan),patch.object(
                ABR,"load_research_originals",return_value=fake_receipt):
            res=P.investigate(
                customer,search_fn=lambda *_:[],fetch_fn=fake_fetch,
                provider_fn=lambda _:report,
                research_context={"customer_id":"CUS-SYN","known_contacts":[],"existing_source_urls":[]})
        self.assertIn(li_url,fetched_urls)
        self.assertTrue(any(f["name"]=="Umutcan Ozkan" and f["role"]=="Head of Raw Material Purchasing" for f in res["findings"]))
        ai_cov=res["coverage"][-1]
        hints=ai_cov["unopened_research_hints"]
        selin_hint=next(h for h in hints if h["name"]=="Selin Arican")
        self.assertTrue(selin_hint["source_opened"])
        self.assertEqual(selin_hint["evidence_grade"],"opened_original_unconfirmed")

    def test_official_personal_email_without_title_and_normalized_external_role_accepted(self):
        baban={"name":"BabanPlastic","domain":"babanplastic.com","country":"印度"}
        footer="BabanPlastic Contact Us info@babanplastic.com salimkhan@babanplastic.com +91 9422206289"
        found=P._independently_supported_official_personal_email(
            footer,baban,"https://babanplastic.com/",
            {"name":"","job_title":"","email":"salimkhan@babanplastic.com"})
        self.assertIsNotNone(found)
        self.assertEqual(found["email"],"salimkhan@babanplastic.com")
        self.assertEqual(found["company_association"],"same_domain")
        self.assertIsNone(P._independently_supported_official_personal_email(
            footer,baban,"https://babanplastic.com/",
            {"name":"","job_title":"","email":"info@babanplastic.com"}))
        fic={"name":"First In Colours","domain":"firstincolours.com","country":"菲律宾"}
        boi="BOI article: Joshua Tan, Product Design & Development Manager of First In Colours, Inc."
        person=P._independently_supported_ai_person(
            boi,fic,"https://boi.gov.ph/news/fic",
            {"name":"Joshua Tan","job_title":"Product Design and Development Manager","email":""})
        self.assertIsNotNone(person)
        self.assertEqual(person["name"],"Joshua Tan")
        pdf="FIRST IN COLOURS ... Noli Q. Jimenez | njimenez@firstincolours.com"
        person2=P._independently_supported_ai_person(
            pdf,fic,"https://www.natureworksllc.com/guide.pdf",
            {"name":"Noli Q. Jimenez","job_title":"","email":"njimenez@firstincolours.com"})
        self.assertIsNotNone(person2)
        self.assertEqual(person2["email"],"njimenez@firstincolours.com")
