import os
import tempfile
import unittest

import db
import crm_contact_research_service as CRS


class CrmContactResearchServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="crm-contact-research-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,domain,status,excluded,created_at,updated_at
               ) VALUES(
                 'CUS-R1','Research Customer','example.com','已发邮件',0,?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_prospect_mx_only_homepage_lead_needs_exact_original_quote(self):
        self.conn.execute(
            """UPDATE customers SET source_primary='Prospect Discovery'
               WHERE id='CUS-R1'""")
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,source,
                 verify_result,email_mx,verified_at,is_do_not_send,role_class)
               VALUES('CON-PROSPECT-1','CUS-R1','info@example.com',
                 'Prospect Discovery / company_homepage','通过',1,?,0,'general')""",
            (db.now_str(),))
        self.conn.commit()
        candidate={'email':'info@example.com','source_type':'company_contact_page',
                   'source_url':'https://example.com/contact',
                   'role_type':'sales_referral','is_gateway':True}
        def research(*, original_proven):
            return {'website':'https://example.com',
                    'contact_research_status':'general_contact_only',
                    'contacts':[candidate],
                    'pages':[{'url':'https://example.com/contact',
                              'text':('Company office: info@example.com' if original_proven
                                      else 'Company office contact form'),
                              'links':[]}],'errors':[]}
        no_quote=CRS.research_customer_contacts(
            self.conn,'CUS-R1',research_fn=lambda site,items:
            research(original_proven=False),allow_official_referral=True)
        self.assertEqual(no_quote['verified_official_contact_count'],0)
        self.assertEqual(no_quote['official_source_recovered_count'],0)
        self.assertNotEqual(no_quote['status'],'verified_contact_found')
        valid=CRS.research_customer_contacts(
            self.conn,'CUS-R1',research_fn=lambda site,items:
            research(original_proven=True),allow_official_referral=True,
            official_page_hints=['https://example.com/contact',
                                 'http://192.168.0.1/internal'])
        self.assertEqual(valid['verified_official_contact_count'],1)
        self.assertEqual(valid['official_source_recovered_count'],1)
        self.assertEqual(valid['status'],'verified_contact_found')
        self.assertEqual(self.conn.execute(
            "SELECT source FROM contacts WHERE id='CON-PROSPECT-1'"
        ).fetchone()[0],'Agent官网研究:https://example.com/contact')
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM contacts WHERE customer_id='CUS-R1'"
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute(
            'SELECT count(*) FROM email_outbox').fetchone()[0],0)
        again=CRS.research_customer_contacts(
            self.conn,'CUS-R1',research_fn=lambda site,items:
            research(original_proven=True),allow_official_referral=True)
        self.assertEqual(again['official_source_recovered_count'],0)

    @staticmethod
    def research_result(*, source_url="https://example.com/contact",
                        source_type="company_contact_page",
                        email="alice@example.com"):
        return {
            "website": "https://example.com/",
            "contact_research_status": "contact_found",
            "errors": [],
            "contacts": [
                {
                    "name": "Alice Nguyen",
                    "job_title": "Procurement Manager",
                    "email": email,
                    "phone": "+84 912 345 678",
                    "whatsapp": None,
                    "source_type": source_type,
                    "source_url": source_url,
                    "source_text": "Alice Nguyen - Procurement Manager",
                    "role_type": "procurement",
                    "role_reason": "procurement title on official contact page",
                    "confidence": 0.92,
                    "verification_status": "verified",
                }
            ],
        }

    def test_imported_mailbox_is_corroborated_in_place_then_waits_for_mx(self):
        import customer_intake as INTAKE
        domain="fictional-polymer.test"
        mailbox="info@"+domain
        lead=INTAKE.cleaned(INTAKE.Lead(
            company_name="Fictional Polymer Supply",
            website="https://"+domain,country="India"))
        created=INTAKE.submit(self.conn,lead,owner="usr_alex",
                              source="external_agent",direct=True)
        self.assertTrue(created["created"])
        cid=created["customer_id"]
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,email_type,source,
               verify_note,verify_result,is_do_not_send,notes)
               VALUES('CON-THIRD-1',?,?,'general',
               'External Agent API:third_party',
               'external_agent_unverified_needs_research','待核验',1,
               'Original imported source only')""",(cid,mailbox))
        self.conn.commit()
        fake={
            "website":"https://"+domain+"/","company_type":"distributor",
            "contact_research_status":"no_contact_found","errors":[],
            "pages":[{
                "url":"https://"+domain+"/products.html",
                "text":"Fictional Polymer Supply industrial materials "+mailbox,
                "links":[]}],"contacts":[]}
        result=CRS.research_customer_contacts(
            self.conn,cid,research_fn=lambda site,items:fake,
            allow_official_referral=True,allow_intake_hold=True)
        self.conn.commit()
        self.assertEqual(result["created_count"],0)
        self.assertEqual(result["official_source_recovered_count"],1)
        contact=dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id='CON-THIRD-1'").fetchone())
        self.assertEqual(contact["source"],
                         "Agent官网研究:https://"+domain+"/products.html")
        self.assertEqual(contact["verify_note"],CRS.PENDING_VERIFY_NOTE)
        self.assertEqual(contact["verify_result"],"待核验")
        self.assertIsNone(contact["email_mx"])
        self.assertEqual(contact["is_do_not_send"],1)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM contacts WHERE customer_id=?",(cid,)).fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            """SELECT COUNT(*) FROM change_log WHERE entity='contacts'
               AND entity_id='CON-THIRD-1' AND field='source'""").fetchone()[0],1)
        again=CRS.research_customer_contacts(
            self.conn,cid,research_fn=lambda site,items:fake,
            allow_official_referral=True,allow_intake_hold=True)
        self.assertEqual(again["created_count"],0)
        self.assertEqual(again["official_source_recovered_count"],0)
        # The existing CRM Worker must now recover a previously deferred
        # first-touch trial without requiring an owner's manual promotion.
        import lanjing_intake_trial_service as TRIAL
        self.conn.execute(
            """INSERT INTO crm_intake_trial_jobs
               (customer_id,stage,next_attempt_at,last_error,updated_at)
               VALUES(?,'auto_deferred_no_contact','2099-01-01 00:00:00',
                   'official_contact_missing_or_suppressed',?)""",
            (cid,db.now_str()))
        self.conn.commit()
        recovered=TRIAL.reconcile_autonomous_contact_gaps(self.conn)
        self.assertEqual(recovered["reopened"],1)
        self.assertEqual(self.conn.execute(
            "SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=?",
            (cid,)).fetchone()[0],"pending")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)


    def test_unconfirmed_external_email_or_human_dnc_remains_held(self):
        import customer_intake as INTAKE
        domain="fictional-polymer.test"
        mailbox="info@"+domain
        lead=INTAKE.cleaned(INTAKE.Lead(
            company_name="Fictional Polymer Supply",
            website="https://"+domain,country="India"))
        result=INTAKE.submit(self.conn,lead,owner="usr_alex",
                             source="external_agent",direct=True)
        self.assertTrue(result["created"])
        cid=result["customer_id"]
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,email,source,verify_note,
               verify_result,is_do_not_send)
               VALUES('CON-THIRD-2',?,?,
               'External Agent API:third_party',
               'external_agent_unverified_needs_research','待核验',1)""",
            (cid,mailbox))
        self.conn.commit()
        def fake(site,products):
            return {
                "website":"https://"+domain+"/",
                "pages":[{"url":"https://"+domain+"/products.html",
                          "text":"Fictional polymers, no published email",
                          "links":[]}],
                "contacts":[{"email":mailbox,
                             "source_url":"https://"+domain+"/products.html",
                             "source_type":"company_product_page",
                             "role_type":"general","is_gateway":True}],
                "contact_research_status":"general_contact_only","errors":[]}
        result=CRS.research_customer_contacts(
            self.conn,cid,research_fn=fake,
            allow_official_referral=True,allow_intake_hold=True)
        self.assertEqual(result["official_source_recovered_count"],0)
        row=self.conn.execute(
            "SELECT source,is_do_not_send FROM contacts WHERE id='CON-THIRD-2'").fetchone()
        self.assertEqual(tuple(row),("External Agent API:third_party",1))
        import services as SV
        SV.log_change(self.conn,"contacts","CON-THIRD-2",
                      "is_do_not_send","0","1",
                      reason="owner refused contact",actor="usr_alex")
        def visible(site,products):
            data=fake(site,products)
            data["pages"][0]["text"]+=" "+mailbox
            return data
        result=CRS.research_customer_contacts(
            self.conn,cid,research_fn=visible,
            allow_official_referral=True,allow_intake_hold=True)
        self.assertEqual(result["official_source_recovered_count"],0)
        self.assertEqual(self.conn.execute(
            "SELECT source FROM contacts WHERE id='CON-THIRD-2'").fetchone()[0],
            "External Agent API:third_party")


    def test_intake_without_imported_email_uses_visible_official_gateway(self):
        import customer_intake as INTAKE
        domain="synthetic-contact-polymer.test"
        lead=INTAKE.cleaned(INTAKE.Lead(
            company_name="Synthetic Contact Polymer Ltd",
            website="https://"+domain,country="India"))
        cid=INTAKE.submit(self.conn,lead,owner="usr_alex",
                          source="external_agent",direct=True)["customer_id"]
        official_url="https://"+domain+"/service.html"
        fake={"website":"https://"+domain+"/",
              "contact_research_status":"no_contact_found","errors":[],
              "pages":[{"url":official_url,"page_type":"homepage",
                        "text":"Contact our team at service@"+domain,
                        "links":[]}],
              "contacts":[]}
        out=CRS.research_customer_contacts(
            self.conn,cid,research_fn=lambda s,prod:fake,
            allow_official_referral=True,allow_intake_hold=True,
            deep_official_channel_recovery=True)
        self.assertEqual(out["created_count"],1)
        rec=self.conn.execute(
            "SELECT email,source,is_do_not_send,verify_result FROM contacts WHERE customer_id=?",
            (cid,)).fetchone()
        self.assertEqual(rec["email"],"service@"+domain)
        self.assertEqual(rec["source"],"Agent官网研究:"+official_url)
        self.assertEqual(rec["is_do_not_send"],0)  # research verification still pending
        self.assertEqual(rec["verify_result"],"待核验")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_intake_locale_footer_recovery_upgrades_two_agent_mailboxes(self):
        from unittest.mock import patch
        import customer_intake as INTAKE
        domain="synthetic-vn-additives.test"
        about="https://"+domain+"/en/company/about-us.html"
        locale="https://"+domain+"/en/"
        lead=INTAKE.cleaned(INTAKE.Lead(
            company_name="Synthetic VN Additives Materials Ltd",
            website="https://"+domain,country="Vietnam"))
        cid=INTAKE.submit(
            self.conn,lead,owner="usr_alex",
            source="external_agent",direct=True)["customer_id"]
        for i,address in enumerate(("info@"+domain,"sales@"+domain)):
            self.conn.execute(
                """INSERT INTO contacts(
                    id,customer_id,email,source,verify_note,
                    verify_result,is_do_not_send)
                    VALUES(?,?,?,'External Agent API:official',
                           'external_agent_unverified_needs_research',
                           '待核验',0)""",
                ("CON-SYN-LOCALE-"+str(i),cid,address))
        self.conn.commit()
        pages=[{"url":about,"page_type":"homepage","text":
                "Synthetic VN Additives Materials, Rubber anti-oxidants.",
                "links":[("/en/products/rubber.html","Rubber")]}]
        fake_research={
            "website":about,"pages":pages,"contacts":[],
            "contact_research_status":"no_contact_found","errors":[],
            "company_type":"distributor","matches":[]}
        calls=[]
        def fetch(url):
            calls.append(url)
            if url!=locale:
                raise RuntimeError("Cannot fetch unrelated site in isolated test")
            return ("<html><body><footer>CONTACT "
                    "Synthetic VN Additives Materials Ltd. "
                    "Email: info@"+domain+"/ sales@"+domain+
                    "</footer></body></html>")
        with patch.object(CRS.PWR,"research_website",return_value=fake_research), \
             patch.object(CRS.PWR,"_default_fetch",side_effect=fetch):
            result=CRS.research_customer_contacts(
                self.conn,cid,allow_official_referral=True,
                allow_intake_hold=True)
        self.assertTrue(calls)
        self.assertEqual(calls,[locale])
        self.assertEqual(result["official_source_recovered_count"],2)
        for row in self.conn.execute(
            "SELECT email,source,verify_result,email_mx FROM contacts WHERE customer_id=?",
            (cid,)):
            self.assertEqual(row["source"],"Agent官网研究:"+locale)
            self.assertEqual(row["verify_result"],"待核验")
            self.assertIsNone(row["email_mx"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_late_agent_enrichment_official_page_is_priority_navigation_hint(self):
        import customer_intake as INTAKE
        import json
        domain="synthetic-additive-vn.test"
        mail="info@"+domain
        path="https://"+domain+"/en/company/about-us.html"
        values=INTAKE.cleaned(INTAKE.Lead(
            company_name="Synthetic Additive Vietnam Ltd",
            website="https://"+domain,country="Vietnam"))
        cid=INTAKE.submit(
            self.conn,values,owner="usr_alex",
            source="external_agent",direct=True)["customer_id"]
        self.conn.execute(
            """INSERT INTO contacts(
                id,customer_id,email,source,verify_note,
                verify_result,is_do_not_send)
                VALUES('CON-LATE-HINT',?,?,
                       'External Agent API:official',
                       'external_agent_unverified_needs_research','待核验',0)""",
            (cid,mail))
        self.conn.execute(
            """INSERT INTO crm_customer_intake(
                id,customer_id,name,domain,country,owner_user_id,source,request_key,status,
                evidence_json,created_at,updated_at)
                VALUES('INT-LATE-SOURCE',?,?,?,?,?, 'external_agent_enrichment',
                       'synthetic-late-intake-reference', 'research_appended',?,?,?)""",
            (cid,"Synthetic Additive Vietnam Ltd",domain,"Vietnam","usr_alex",
             json.dumps([
                 "https://unrelated-directory.test/buyer",
                 path,
             ]),db.now_str(),db.now_str()))
        self.conn.commit()
        visited=[]
        def fake_research(site,products):
            visited.append(site)
            if site==path:
                return {
                    "website":"https://"+domain+"/",
                    "pages":[{"url":path,"text":"Official company inquiries "+mail,
                              "links":[],"page_type":"contact"}],
                    "contacts":[{"email":mail,"source_type":"company_contact_page",
                                 "source_url":path,"is_gateway":True,
                                 "verification_status":"discovered"}],
                    "contact_research_status":"general_contact_only",
                    "errors":[]}
            return {"website":"https://"+domain+"/",
                    "pages":[{"url":"https://"+domain+"/",
                              "text":"Industrial polymer supplier","links":[]}],
                    "contacts":[],"contact_research_status":"no_contact_found",
                    "errors":[]}
        out=CRS.research_customer_contacts(
            self.conn,cid,research_fn=fake_research,
            allow_official_referral=True,allow_intake_hold=True)
        self.assertTrue(visited)
        self.assertEqual(visited[0],path)
        self.assertNotIn("https://unrelated-directory.test/buyer",visited)
        self.assertEqual(out["official_source_recovered_count"],1)
        r=self.conn.execute(
            "SELECT email,source,verify_result,email_mx FROM contacts WHERE id='CON-LATE-HINT'"
        ).fetchone()
        self.assertEqual(r["email"],mail)
        self.assertEqual(r["source"],"Agent官网研究:"+path)
        self.assertEqual(r["verify_result"],"待核验")
        self.assertIsNone(r["email_mx"])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_official_contact_snippet_in_footer_remains_visible_to_provider(self):
        text=("Industrial polymer products. " + ("Catalog overview. "*180) +
              "Write to purchasing@example.com for procurement enquiries.")
        evidence=CRS._official_evidence({"pages":[{
            "url":"https://example.com/contact",
            "text":text,
        }]})
        self.assertEqual(len(evidence),1)
        self.assertIn("purchasing@example.com",evidence[0]["excerpt"])
        self.assertIn("procurement enquiries",evidence[0]["excerpt"])
        self.assertLessEqual(len(evidence[0]["excerpt"]),1800)
        self.assertNotIn("purchasing@example.com",text[:700])
        self.assertEqual(evidence[0]["source_url"],"https://example.com/contact")

    def test_official_contact_is_saved_as_non_sendable_pending_candidate(self):
        result = CRS.research_customer_contacts(
            self.conn,
            "CUS-R1",
            research_fn=lambda website, products: self.research_result(),
        )
        self.conn.commit()

        self.assertTrue(result["ok"])
        self.assertEqual(result["created_count"], 1)
        row = dict(self.conn.execute(
            "SELECT * FROM contacts WHERE customer_id='CUS-R1'"
        ).fetchone())
        self.assertEqual(row["name"], "Alice Nguyen")
        self.assertEqual(row["role"], "Procurement Manager")
        self.assertEqual(row["role_class"], "采购")
        self.assertEqual(row["email"], "alice@example.com")
        self.assertEqual(row["verify_result"], "待核验")
        self.assertIsNone(row["verified_at"])
        self.assertEqual(row["is_primary"], 0)
        self.assertEqual(row["is_fallback"], 0)
        self.assertEqual(row["is_do_not_send"], 0)
        # An unverified official mailbox is not automatically DNC.
        # Its verification hold still prevents automated outreach.
        self.assertTrue(row["source"].startswith("Agent官网研究:https://example.com/contact"))
        self.assertIn("核验通过前禁止外发", row["verify_note"])
        self.assertIn("Agent官网联系人候选", row["notes"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0
        )

    def test_explicit_official_profile_url_is_researched_before_group_domain(self):
        self.conn.execute(
            "UPDATE customers SET domain='group.example',profile_md=? WHERE id='CUS-R1'",
            ("官网：https://chem.example.com/about/；该页面为具体化学业务官网。",),
        )
        self.conn.commit()
        calls = []
        def research(site, products):
            calls.append(site)
            if "chem.example.com" in site:
                return self.research_result(
                    source_url="https://chem.example.com/contact",
                    email="buyer@chem.example.com",
                )
            return {"website": site, "contact_research_status": "no_contact_found", "errors": [], "contacts": [], "pages": []}
        result = CRS.research_customer_contacts(self.conn, "CUS-R1", research_fn=research)
        self.conn.commit()
        self.assertTrue(calls)
        self.assertIn("chem.example.com", calls[0])
        self.assertEqual(result["actionable_created_count"], 1)
        row = self.conn.execute("SELECT email FROM contacts WHERE customer_id='CUS-R1'").fetchone()
        self.assertEqual(row["email"], "buyer@chem.example.com")

    def test_generic_gateway_is_saved_but_not_reported_as_verified_buying_contact(self):
        def gateway(_website,_products):
            return {
                "website":"https://example.com",
                "contact_research_status":"general_contact_only","errors":[],
                "contacts":[{
                    "email":"info@example.com","name":None,
                    "source_type":"company_contact_page",
                    "source_url":"https://example.com/contact",
                    "role_type":"general","is_gateway":True,
                    "verification_status":"discovered"}]}
        result=CRS.research_customer_contacts(
            self.conn,"CUS-R1",research_fn=gateway,
            allow_official_referral=True)
        self.assertEqual(result["created_count"],1)
        self.assertEqual(result["actionable_created_count"],1) # candidate lead only
        self.assertEqual(result["verified_contact_count"],0)
        self.assertEqual(result["verified_buyer_count"],0)
        self.assertEqual(result["status"],"contact_candidate_pending_verification")
        self.assertEqual(self.conn.execute(
            "SELECT is_do_not_send FROM contacts WHERE email='info@example.com'"
        ).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_generic_unknown_phone_from_official_site_is_not_persisted_as_contact(self):
        def research(site, products):
            return {
                "website": "https://example.com/",
                "contact_research_status": "contact_found",
                "errors": [],
                "pages": [{"url": "https://example.com/locations", "text": "Global offices"}],
                "contacts": [{
                    "name": None, "job_title": None, "email": None,
                    "phone": "+1 555 000 0000", "whatsapp": None,
                    "source_type": "company_team_page",
                    "source_url": "https://example.com/locations",
                    "source_text": "Global offices +1 555 000 0000",
                    "role_type": "unknown", "is_gateway": False,
                    "verification_status": "discovered",
                }],
            }
        result = CRS.research_customer_contacts(self.conn, "CUS-R1", research_fn=research)
        self.conn.commit()
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["actionable_created_count"], 0)
        self.assertEqual(result["status"], "non_actionable_contact_only")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-R1'").fetchone()[0], 0)

    def test_repeat_research_is_idempotent_for_same_customer_channel(self):
        fn = lambda website, products: self.research_result()
        first = CRS.research_customer_contacts(self.conn, "CUS-R1", research_fn=fn)
        self.conn.commit()
        second = CRS.research_customer_contacts(self.conn, "CUS-R1", research_fn=fn)
        self.conn.commit()

        self.assertEqual(first["created_count"], 1)
        self.assertEqual(second["created_count"], 0)
        self.assertEqual(second["existing_count"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-R1'"
            ).fetchone()[0],
            1,
        )

    def test_cross_customer_channel_conflict_is_not_auto_inserted(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,domain,status,excluded,created_at,updated_at
               ) VALUES(
                 'CUS-R2','Other Customer','other.example','已发邮件',0,?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,email,is_primary,is_fallback,is_do_not_send
               ) VALUES(
                 'CON-OTHER','CUS-R2','Existing Buyer','alice@example.com',1,0,0
               )"""
        )
        self.conn.commit()

        result = CRS.research_customer_contacts(
            self.conn,
            "CUS-R1",
            research_fn=lambda website, products: self.research_result(),
        )
        self.conn.commit()

        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["conflict_count"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM contacts WHERE customer_id='CUS-R1'"
            ).fetchone()[0],
            0,
        )

    def test_non_official_or_mismatched_source_is_skipped(self):
        result = CRS.research_customer_contacts(
            self.conn,
            "CUS-R1",
            research_fn=lambda website, products: self.research_result(
                source_url="https://directory.example.net/alice",
                source_type="company_contact_page",
            ),
        )
        self.conn.commit()
        self.assertEqual(result["created_count"], 0)
        self.assertEqual(result["skipped"][0]["reason"], "source_domain_mismatch")

    def test_missing_official_domain_blocks_research_before_fetch(self):
        self.conn.execute(
            "UPDATE customers SET domain=NULL WHERE id='CUS-R1'"
        )
        self.conn.commit()
        calls = []
        result = CRS.research_customer_contacts(
            self.conn,
            "CUS-R1",
            research_fn=lambda website, products: calls.append(website),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "missing_official_domain")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
