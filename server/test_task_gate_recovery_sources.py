import datetime
import os
import tempfile
import unittest

import db
import task_gate_service as TGS
import task_gate_recovery_source_service as S
import prospect_public_directory_provider as PPD
import prospect_website_research as PWR


class GateRecoverySourceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="gate-source-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,domain,country,tz,status,created_at,updated_at
               ) VALUES('CUS-S1','Source Test','source.example','India',NULL,'跟进中',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,website,domain,discovery_status,
                 total_score,crm_customer_id,created_at,updated_at
               ) VALUES(
                 'PRO-S1','Source Test','India','https://source.example',
                 'source.example','promoted_to_crm',70,'CUS-S1',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_gate(self, gate_type, tid=None):
        tid = tid or ("TSK-" + gate_type.upper().replace("_", "-"))
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send,processing_state,task_type
               ) VALUES(?,?,?,?,?,'A','','open',?,?,0,'needs_human','human_review')""",
            (tid, "CUS-S1", "gate", now[:16], "action", now, now),
        )
        gate = TGS.upsert_gate(
            self.conn, task_id=tid, gate_type=gate_type,
            gate_source="test", evidence={"reason": gate_type}, actor="test",
        )
        self.conn.commit()
        return tid, gate

    def source(self, plan, source_id):
        return next(x for x in plan["sources"] if x["source_id"] == source_id)

    def test_contract_has_requested_sources_and_linkedin_never_outreach(self):
        c = S.contract()
        requested = {
            "official_website", "contact_page", "team_page", "distributor_page",
            "public_company_directory", "industry_association",
            "known_accepted_source", "whatsapp_registration", "linkedin_public",
        }
        self.assertTrue(requested.issubset(set(c["sources"])))
        linkedin = c["sources"]["linkedin_public"]
        self.assertFalse(linkedin["auto_execute_allowed"])
        self.assertFalse(linkedin["outreach_allowed"])
        self.assertTrue(c["linkedin"]["public_research_only"])
        self.assertFalse(c["linkedin"]["auto_message"])
        self.assertFalse(c["send_authority"])
        self.assertFalse(c["advances_gate_attempt"])

    def test_gate_source_order_is_deterministic_and_exhausted_does_not_restart_web_loop(self):
        self.assertEqual(
            list(S.GATE_SOURCE_POLICY["no_valid_email"])[:5],
            [
                "known_accepted_source", "contact_page", "team_page",
                "official_website", "whatsapp_registration",
            ],
        )
        self.assertEqual(
            S.GATE_SOURCE_POLICY["provider_failure"],
            ("provider_retry",),
        )
        exhausted = S.GATE_SOURCE_POLICY["repeated_research_exhausted"]
        self.assertEqual(
            exhausted, ("known_accepted_source", "linkedin_public")
        )
        forbidden = {
            "official_website", "contact_page", "team_page", "distributor_page",
            "public_company_directory", "industry_association",
            "whatsapp_registration",
        }
        self.assertFalse(forbidden.intersection(exhausted))

    def test_no_valid_email_plan_uses_safe_existing_provenance_and_configured_sources(self):
        now = db.now_str()
        # Accepted formal channel.
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,email,phone,whatsapp,is_primary,is_fallback,
                 is_do_not_send,source,verify_result,email_mx
               ) VALUES(
                 'CON-ACC','CUS-S1','Buyer','Procurement','buyer@source.example',
                 '+919999999999',NULL,1,0,0,'manual verified','通过',1
               )"""
        )
        # Accepted prospect phone promoted to exact formal contact, eligible for
        # read-only WA lookup planning.
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,job_title,role_type,email,phone,whatsapp,linkedin,
                 wa_lookup_status,source_type,source_url,confidence,verification_status,
                 is_primary,is_fallback,created_at,updated_at
               ) VALUES(
                 'PC-WA','PRO-S1','WA Buyer','Procurement','procurement',NULL,
                 '+919111111111',NULL,'https://www.linkedin.com/in/wa-buyer',
                 'not_checked','company_contact_page','https://source.example/contact',
                 .90,'accepted',0,1,?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,phone,is_primary,is_fallback,is_do_not_send,
                 source,verify_result,notes
               ) VALUES(
                 'CON-WA','CUS-S1','WA Buyer','Procurement','+919111111111',
                 0,1,0,'Prospect Promotion','通过',
                 'Prospect PRO-S1 / contact PC-WA'
               )"""
        )
        # Existing third-party public evidence.
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,job_title,role_type,email,source_type,source_url,
                 confidence,verification_status,created_at,updated_at
               ) VALUES(
                 'PC-DIR','PRO-S1','Directory Buyer','Buyer','procurement',
                 'dir@source.example','public_directory','https://directory.example/company',
                 .50,'discovered',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO discovery_providers(
                 provider_id,provider_type,display_name,is_enabled,config_json,created_at,updated_at
               ) VALUES(
                 'pub-test','public_directory','Public',1,
                 '{"directory_urls":["https://directory.example/list"]}',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO discovery_providers(
                 provider_id,provider_type,display_name,is_enabled,config_json,created_at,updated_at
               ) VALUES(
                 'assoc-test','association_directory','Association',1,
                 '{"directory_urls":["https://association.example/members"]}',?,?
               )""",
            (now, now),
        )
        tid, _ = self.add_gate("no_valid_email", "TSK-SAFE")
        plan = S.build_plan(self.conn, tid)

        self.assertEqual(plan["source_order"][0], "known_accepted_source")
        self.assertEqual(plan["gate_type"], "no_valid_email")
        self.assertEqual(plan["official_domain"], "source.example")
        self.assertTrue(self.source(plan, "known_accepted_source")["available"])
        self.assertTrue(self.source(plan, "contact_page")["available"])
        self.assertTrue(self.source(plan, "team_page")["available"])
        self.assertTrue(self.source(plan, "distributor_page")["available"])
        self.assertTrue(self.source(plan, "public_company_directory")["available"])
        self.assertTrue(self.source(plan, "industry_association")["available"])
        wa = self.source(plan, "whatsapp_registration")
        self.assertTrue(wa["available"])
        self.assertEqual(wa["candidates"][0]["formal_contact_ids"], ["CON-WA"])
        linkedin = self.source(plan, "linkedin_public")
        self.assertTrue(linkedin["available"])
        self.assertFalse(linkedin["auto_execute_allowed"])
        self.assertFalse(linkedin["outreach_allowed"])
        self.assertIn("whatsapp_registration", plan["automatic_ready"])
        self.assertIn("linkedin_public", plan["manual_research"])
        self.assertTrue(plan["can_execute_now"])
        self.assertFalse(plan["creates_outbox"])
        self.assertFalse(plan["outreach_allowed"])
        self.assertFalse(plan["advances_attempt"])

    def test_wa_registration_requires_accepted_official_promoted_phone(self):
        now = db.now_str()
        # Public-directory phone is deliberately not eligible for automatic WA lookup.
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,name,job_title,role_type,phone,wa_lookup_status,
                 source_type,source_url,confidence,verification_status,created_at,updated_at
               ) VALUES(
                 'PC-UNSAFE','PRO-S1','Directory Contact','Buyer','procurement',
                 '+919222222222','not_checked','public_directory',
                 'https://directory.example/company',.7,'accepted',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,phone,is_do_not_send,source,verify_result,notes
               ) VALUES(
                 'CON-UNSAFE','CUS-S1','Directory Contact','Buyer','+919222222222',
                 0,'Directory','通过','Prospect PRO-S1 / contact PC-UNSAFE'
               )"""
        )
        tid, _ = self.add_gate("no_confirmed_whatsapp", "TSK-WA-SAFE")
        plan = S.build_plan(self.conn, tid)
        wa = self.source(plan, "whatsapp_registration")
        self.assertFalse(wa["available"])
        self.assertEqual(wa["reason"], "no_safe_wa_lookup_candidate")
        self.assertEqual(wa["candidates"], [])

    def test_missing_domain_disables_official_sources_without_guessing(self):
        self.conn.execute(
            "UPDATE customers SET domain=NULL WHERE id='CUS-S1'"
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET domain=NULL,website=NULL WHERE id='PRO-S1'"
        )
        tid, _ = self.add_gate("no_contact", "TSK-NODOM")
        plan = S.build_plan(self.conn, tid)
        self.assertIsNone(plan["official_domain"])
        for source_id in (
            "official_website", "contact_page", "team_page", "distributor_page"
        ):
            source = self.source(plan, source_id)
            self.assertFalse(source["available"])
            self.assertEqual(source["reason"], "missing_official_domain")

    def test_repeated_research_exhausted_plan_is_manual_bounded(self):
        now = db.now_str()
        self.conn.execute(
            """UPDATE prospect_candidates
               SET linkedin_url='https://www.linkedin.com/company/source-test'
               WHERE id='PRO-S1'"""
        )
        tid, _ = self.add_gate(
            "repeated_research_exhausted", "TSK-EXHAUSTED"
        )
        plan = S.build_plan(self.conn, tid)
        self.assertEqual(
            plan["source_order"],
            ["known_accepted_source", "linkedin_public"],
        )
        self.assertNotIn("official_website", plan["automatic_ready"])
        self.assertNotIn("public_company_directory", plan["automatic_ready"])
        self.assertIn("linkedin_public", plan["manual_research"])
        self.assertFalse(self.source(plan, "linkedin_public")["outreach_allowed"])

    def test_preview_is_read_only(self):
        tid, gate = self.add_gate("no_timezone", "TSK-PREVIEW")
        before = dict(self.conn.execute(
            """SELECT attempt_count,next_check_at,last_recovery_at,last_result,
                      exhausted_at,updated_at,evidence_json
               FROM task_gates WHERE id=?""",
            (gate["id"],),
        ).fetchone())
        old_get = S.get_conn
        S.get_conn = lambda: db.get_conn(self.path)
        try:
            preview = S.preview(due_only=True)
        finally:
            S.get_conn = old_get
        after = dict(self.conn.execute(
            """SELECT attempt_count,next_check_at,last_recovery_at,last_result,
                      exhausted_at,updated_at,evidence_json
               FROM task_gates WHERE id=?""",
            (gate["id"],),
        ).fetchone())
        self.assertEqual(before, after)
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["items"][0]["task_id"], tid)

    def test_distributor_page_is_official_same_domain_research_source(self):
        pages = {
            "https://source.example/": """
              <html><body>
                <a href="/distributors">Our Distributors</a>
              </body></html>
            """,
            "https://source.example/distributors": """
              <html><body>
                Distributor Support sales@source.example
              </body></html>
            """,
        }
        result = PWR.research_website(
            "https://source.example", [],
            fetcher=lambda url: pages[url],
            max_pages=3,
        )
        distributor_pages = [
            p for p in result["pages"] if p["page_type"] == "distributor"
        ]
        self.assertEqual(len(distributor_pages), 1)
        contacts = [
            c for c in result["contacts"]
            if c.get("source_type") == "company_distributor_page"
        ]
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0]["email"], "sales@source.example")

    def test_public_directory_provider_keeps_public_provenance_and_external_links(self):
        html = """
          <html><body>
            <a href="/internal/acme">Internal profile</a>
            <a href="https://acme.example/about">Acme Plastics</a>
            <a href="https://beta.example/">Beta Polymer</a>
          </body></html>
        """
        rows = PPD.discover(
            directory_urls=["https://directory.example/companies"],
            country="India",
            product_codes=["AO-1010"],
            fetcher=lambda _: html,
        )
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(x["source_type"] == "public_directory" for x in rows))
        self.assertTrue(all(
            x["source_url"] == "https://directory.example/companies"
            for x in rows
        ))
        self.assertEqual(
            {x["url"] for x in rows},
            {"https://acme.example/", "https://beta.example/"},
        )


if __name__ == "__main__":
    unittest.main()
