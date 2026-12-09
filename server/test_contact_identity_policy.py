import unittest
import contact_identity_policy as I
import prospect_website_research as P
import crm_contact_research_service as R
from test_ai_writing_three_layer_s1 import S1Contracts
from test_crm_contact_research_service import CrmContactResearchServiceTests
import ai_sales_draft_service as W
import ai_draft_integrity_service as Q
import ai_commercial_contracts as C

class IdentityTests(unittest.TestCase):
    def test_literal_role_before_name(self):
        e=I.literal_identity("elena.rossi@example.invalid","Assistenza Tecnica Elena Rossi elena.rossi@example.invalid")
        self.assertEqual(e,{"name":"Elena Rossi","job_title":"Technical Assistance"})
    def test_explicit_initial_and_phone(self):
        e=I.literal_identity("a.rossi@example.invalid","Contact Anna Rossi Phone: 123.456.789 Fax: 012.456.789 a.rossi@example.invalid")
        self.assertEqual(e["name"],"Anna Rossi")
        self.assertIsNone(e["job_title"])
    def test_no_name_from_address_or_nearby_unrelated_name(self):
        for excerpt in ["chris@example.invalid", "Alice Rossi bob.smith@example.invalid", "Anna Rossi info@example.invalid"]:
            self.assertEqual(I.literal_identity(excerpt.split()[-1],excerpt),{})
    def test_shared_mailbox_overrides_person(self):
        for address,kind in [("info@example.invalid","general"),("purchase@example.invalid","department"),("sales-team@example.invalid","department"),("chris@example.invalid","unknown")]:
            self.assertEqual(I.mailbox_kind(address),kind)
        self.assertEqual(I.mailbox_kind("sales@example.invalid","Alice Rossi"),"department")
    def test_unknown_identity_allows_hello_without_guessing(self):
        contact={"name":None,"email":"val@example.invalid"}
        ctx=I.recipient_context(contact)
        self.assertEqual(ctx["mailbox_kind"],"unknown")
        self.assertIsNone(ctx["recorded_person_name"])
        self.assertIn("company-team greeting",ctx["greeting_advice"])
        self.assertIn("do not infer a personal name",ctx["greeting_advice"].lower())
        self.assertTrue(ctx["quality_only"])
        self.assertIsNone(I.review_greeting(contact,"Dear Example Team,\n\nWe supply additives."))
        self.assertIn("never force Team",ctx["greeting_advice"])
        for stage in ("first_touch","followup","reply"):
            self.assertIsNone(I.review_greeting(contact,"Hello,\n\nWe supply additives.",stage=stage))
            self.assertIsNone(I.review_greeting(contact,"Hi,",stage=stage))
        self.assertIsNone(I.review_greeting(contact,"Thank you for your reply.\n\nHello,"))
        self.assertEqual(I.recipient_context({"name":"val@example.invalid","email":"val@example.invalid"})["mailbox_kind"],"unknown")
    def test_named_and_shared_address_greeting_advice(self):
        named={"name":"Anna Rossi","email":"anna@example.invalid"}
        self.assertIn("reliably tied",I.recipient_context(named)["greeting_advice"])
        self.assertIsNone(I.review_greeting(named,"Dear Anna,\n\nWe supply additives."))
        self.assertEqual(I.review_greeting(named,"Hi,\n\nWe supply additives.",stage="first_touch"),"bare_greeting_prefer_person_or_company_team")
        self.assertIsNone(I.review_greeting({"email":"info@example.invalid"},"Dear Example Team,"))
        self.assertIsNone(I.review_greeting({"email":"purchase@example.invalid"},"Dear Purchasing Team,"))
        for contact in (named,{"email":"info@example.invalid"},{"email":"purchase@example.invalid"}):
            self.assertEqual(I.review_greeting(contact,"Hello,",stage="first_touch"),"bare_greeting_prefer_person_or_company_team")
            for stage in ("followup","reply"):
                self.assertIsNone(I.review_greeting(contact,"Hello,",stage=stage))

    def test_website_parser(self):
        page={"url":"https://example.invalid/contact","page_type":"contact","text":"Assistenza Tecnica Elena Rossi elena.rossi@example.invalid"}
        contacts=P._contact_candidates(page)
        c=next(x for x in contacts if x.get("email")=="elena.rossi@example.invalid")
        self.assertEqual(c["name"],"Elena Rossi")
        self.assertEqual(c["job_title"],"Technical Assistance")

class ExistingContactTests(CrmContactResearchServiceTests):
    def test_fill_missing_identity_not_permission(self):
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,email_type,is_do_not_send,verify_result) VALUES('CON-OLD','CUS-R1','elena.rossi@example.com','general',1,'退信')")
        customer=dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-R1'").fetchone())
        c={"email":"elena.rossi@example.com","source_type":"company_contact_page","source_url":"https://example.com/contact","source_text":"Assistenza Tecnica Elena Rossi elena.rossi@example.com"}
        R.persist_candidates(self.conn,customer,{"contacts":[c]},allow_official_referral=True)
        row=dict(self.conn.execute("SELECT * FROM contacts WHERE id='CON-OLD'").fetchone())
        self.assertEqual((row["name"],row["role"],row["email_type"]),("Elena Rossi","Technical Assistance","named"))
        self.assertEqual((row["is_do_not_send"],row["verify_result"]),(1,"退信"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
    def test_conflicting_name_not_overwritten(self):
        self.conn.execute("INSERT INTO contacts(id,customer_id,name,email) VALUES('CON-OLD','CUS-R1','Anna Rossi','elena.rossi@example.com')")
        customer=dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-R1'").fetchone())
        R.persist_candidates(self.conn,customer,{"contacts":[{"email":"elena.rossi@example.com","source_type":"company_contact_page","source_url":"https://example.com/contact","source_text":"Assistenza Tecnica Elena Rossi elena.rossi@example.com"}]},allow_official_referral=True)
        self.assertEqual(self.conn.execute("SELECT name FROM contacts WHERE id='CON-OLD'").fetchone()[0],"Anna Rossi")

class WriterTests(S1Contracts):
    def test_shared_context_and_soft_review(self):
        self.c.execute("UPDATE contacts SET name='Elena Rossi',email='elena.rossi@synthetic.test' WHERE id='CON-X'")
        for stage in ("first_touch","followup"):
            ctx=self.context(stage=stage)
            self.assertEqual(W.provider_payload(ctx)["contact"]["identity_and_greeting"]["mailbox_kind"],"named")
            d=C.DraftProposalV1(ctx.context_hash,ctx.customer_id,ctx.channel,ctx.stage,"MCA supply for compounds","Dear Synthetic Team,\nWe supply MCA.",["MCA"])
            r=Q.review(ctx,d)
            self.assertIn("named_recipient_team_greeting",r.soft_advisories)
            self.assertEqual(r.hard_errors,[])
            self.assertTrue(r.ready_for_human_review)
    def test_unnamed_team_and_bare_hello_are_not_hard_gates(self):
        self.c.execute("UPDATE contacts SET name=NULL,email='alias@synthetic.test' WHERE id='CON-X'")
        for stage in ("first_touch","followup","reply"):
            ctx=self.context(stage=stage)
            identity=W.provider_payload(ctx)["contact"]["identity_and_greeting"]
            self.assertIsNone(identity["recorded_person_name"])
            self.assertIn("company-team greeting",identity["greeting_advice"])
            for greeting,expected in (("Dear Synthetic Team,",False),("Hello,",False)):
                draft=C.DraftProposalV1(ctx.context_hash,ctx.customer_id,ctx.channel,ctx.stage,
                    "MCA supply for compounds",greeting+"\nWe supply MCA.",["MCA"])
                result=Q.review(ctx,draft)
                self.assertEqual(result.hard_errors,[])
                self.assertTrue(result.ready_for_human_review)
                self.assertEqual("bare_greeting_prefer_person_or_company_team" in result.soft_advisories,expected)
                self.assertNotIn("unresolved_recipient_team_greeting",result.soft_advisories)
    def test_old_quote_is_not_current_greeting(self):
        self.assertIsNone(I.review_greeting({"name":"Elena Rossi","email":"elena.rossi@example.invalid"},"Dear Elena,\n\nNew text.\n--- Original Message ---\nDear Team,"))

class StructuredIdentityTests(unittest.TestCase):
    def test_exact_structured_card_has_role_and_address(self):
        c={"name":"Anna Rossi","job_title":"Purchasing Manager","email":"arossi@example.invalid","source_type":"company_team_page","source_text":"Anna Rossi · Purchasing Manager · arossi@example.invalid"}
        self.assertEqual(I.candidate_identity(c),{"name":"Anna Rossi","job_title":"Purchasing Manager"})
        self.assertEqual(I.candidate_identity({**c,"source_text":c["source_text"]+" Bob Rossi bob@example.invalid"}),{})
    def test_rd_shared_route(self):
        self.assertEqual(I.mailbox_kind("researchdevelopment@example.invalid","Example R&D"),"department")

class RoleOrderTests(unittest.TestCase):
    def test_name_role_email(self):
        self.assertEqual(I.literal_identity("elena.rossi@example.invalid","Elena Rossi - Procurement - elena.rossi@example.invalid"),{"name":"Elena Rossi","job_title":"Procurement"})
    def test_different_person_role_not_transferred(self):
        self.assertEqual(I.literal_identity("elena.rossi@example.invalid","Procurement Bob Smith bob.smith@example.invalid Elena Rossi elena.rossi@example.invalid"),{"name":"Elena Rossi","job_title":None})


class BilingualAndPublicMailboxDirectPersonTests(unittest.TestCase):
    def test_bilingual_business_card_person_name_extraction(self):
        self.assertEqual(I.person_name("David Park / 박 금 조"), "David Park")
        self.assertEqual(I.person_name("박 금 조 / David Park"), "David Park")
        self.assertEqual(I.person_name("David Park (박금조)"), "David Park")
        self.assertEqual(I.person_name("张伟 / Wei Zhang"), "Wei Zhang")
        self.assertEqual(I.person_name("David Park / CEO"), "David Park")
        self.assertEqual(I.person_name("박금조"), "박금조")
        # Role / department strings and multi-person strings remain rejected
        self.assertIsNone(I.person_name("Sales / Logistics"))
        self.assertIsNone(I.person_name("Customs / Logistics"))
        self.assertIsNone(I.person_name("Alice Rossi / Bob Smith"))
        self.assertIsNone(I.person_name("val@example.invalid"))

    def test_case_2a_bilingual_card_on_company_mailbox(self):
        contact = {
            "id": "CON-HTS",
            "name": "David Park / 박 금 조",
            "role": "CEO / 대표이사",
            "email": "hts@htsolution.co.kr",
        }
        ctx = I.recipient_context(contact, company_name="HTS / Hightech Solution / 주식회사 하이텍솔루션")
        self.assertEqual(ctx["mailbox_kind"], "named")
        self.assertEqual(ctx["recorded_person_name"], "David Park")
        self.assertEqual(ctx["target_person_name"], "David Park")
        self.assertEqual(ctx["target_person_role"], "CEO / 대표이사")
        self.assertEqual(ctx["addressed_person_source"], "contact_record")
        self.assertTrue(ctx["direct_to_person"])
        self.assertIn("David Park", ctx["greeting_advice"])
        self.assertEqual(
            I.review_greeting(contact, "Dear Hightech Solution Team,\n\nWe supply polymer additives."),
            "named_recipient_team_greeting",
        )
        self.assertIsNone(
            I.review_greeting(contact, "Dear David,\n\nWe supply polymer additives.")
        )

    def test_case_2a_named_ceo_on_general_info_mailbox(self):
        contact = {
            "id": "CON-INFO-CEO",
            "name": "Hans Mueller",
            "role": "CEO",
            "email": "info@acme-poly.de",
        }
        ctx = I.recipient_context(contact, company_name="Acme Polymer GmbH")
        # Truthful mailbox classification stays general, while addressing is direct-to-person
        self.assertEqual(ctx["mailbox_kind"], "general")
        self.assertEqual(ctx["recorded_person_name"], "Hans Mueller")
        self.assertEqual(ctx["target_person_name"], "Hans Mueller")
        self.assertEqual(ctx["addressed_person_source"], "contact_record")
        self.assertTrue(ctx["direct_to_person"])
        self.assertIn("Hans Mueller", ctx["greeting_advice"])
        self.assertIn("Do NOT use a '<Company> Team'", ctx["greeting_advice"])
        self.assertEqual(
            I.review_greeting(contact, "Dear Acme Polymer Team,\n\nWe supply additives."),
            "named_recipient_team_greeting",
        )
        self.assertIsNone(
            I.review_greeting(contact, "Dear Mr. Mueller,\n\nWe supply additives.")
        )

    def test_case_2b_unnamed_general_mailbox_uses_confirmed_customer_decision_maker(self):
        public_contact = {"id": "CON-1", "name": "", "email": "info@polymers.pl"}
        contacts = [
            public_contact,
            {"id": "CON-2", "name": "Marek Nowak", "role": "CEO", "email": ""},
            {"id": "CON-3", "name": "Anna Kowalska", "role": "Purchasing Manager", "role_class": "procurement", "email": ""},
            {"id": "CON-4", "name": "Jan Kowalski", "role": "", "email": "jan@polymers.pl"},
        ]
        ctx = I.recipient_context(public_contact, customer_contacts=contacts, company_name="Polymers Sp. z o.o.")
        self.assertEqual(ctx["mailbox_kind"], "general")
        self.assertIsNone(ctx["recorded_person_name"])
        # Procurement outranks CEO
        self.assertEqual(ctx["target_person_name"], "Anna Kowalska")
        self.assertEqual(ctx["target_person_role"], "Purchasing Manager")
        self.assertEqual(ctx["addressed_person_source"], "customer_decision_maker")
        self.assertTrue(ctx["direct_to_person"])
        self.assertIn("Anna Kowalska", ctx["greeting_advice"])
        self.assertEqual(
            I.review_greeting(
                public_contact,
                "Dear Polymers Team,\n\nPlease forward to purchasing.",
                customer_contacts=contacts,
                company_name="Polymers Sp. z o.o.",
            ),
            "named_recipient_team_greeting",
        )

    def test_case_2b_bounced_buyer_allowed_but_opted_out_or_left_company_excluded(self):
        public_contact = {"id": "CON-1", "name": None, "email": "info@alpha.de"}
        contacts = [
            public_contact,
            {"id": "CON-2", "name": "Opt Out Buyer", "role": "Purchasing Manager", "is_do_not_send": 1, "notes": "明确拒绝 / opt-out"},
            {"id": "CON-3", "name": "Former Buyer", "role": "Procurement Director", "notes": "已离职 left company"},
            {"id": "CON-4", "name": "Klaus Weber", "role": "Managing Director", "email": "k.weber@alpha.de", "is_do_not_send": 1, "verify_result": "退信"},
        ]
        ctx = I.recipient_context(public_contact, customer_contacts=contacts, company_name="Alpha GmbH")
        self.assertEqual(ctx["target_person_name"], "Klaus Weber")
        self.assertTrue(ctx["direct_to_person"])

    def test_case_2b_does_not_apply_to_non_decision_maker_or_personal_unknown_email(self):
        # Non-decision-maker with no role is NOT promoted
        public_contact = {"id": "CON-1", "name": None, "email": "info@beta.de"}
        contacts = [
            public_contact,
            {"id": "CON-2", "name": "Regular Staff", "role": "Receptionist", "email": ""},
        ]
        ctx = I.recipient_context(public_contact, customer_contacts=contacts, company_name="Beta GmbH")
        self.assertIsNone(ctx["target_person_name"])
        self.assertFalse(ctx["direct_to_person"])
        self.assertIn("company-team greeting", ctx["greeting_advice"])

        # Personal-looking unknown email must NEVER borrow a different person's name
        unknown_personal = {"id": "CON-1", "name": None, "email": "john.smith@beta.de"}
        ceo_contacts = [
            unknown_personal,
            {"id": "CON-2", "name": "Anna Kowalska", "role": "Purchasing Manager", "email": ""},
        ]
        ctx_personal = I.recipient_context(unknown_personal, customer_contacts=ceo_contacts, company_name="Beta GmbH")
        self.assertIsNone(ctx_personal["target_person_name"])
        self.assertFalse(ctx_personal["direct_to_person"])

    def test_merge_legacy_preserves_case_2b_direct_to_person_and_clears_gateway_mode(self):
        import ai_writing_input_projection as PROJ
        legacy_ig = I.recipient_context(
            {"id": "CON-1", "name": "", "email": "info@polymers.pl"},
            customer_contacts=[
                {"id": "CON-2", "name": "Anna Kowalska", "role": "Purchasing Manager", "email": ""}
            ],
            company_name="Polymers",
        )
        model_payload = {
            "commercial_context_hash": "hash-1",
            "customer": {"name": "Polymers"},
            "contact": {
                "email": "info@polymers.pl",
                "identity_and_greeting": I.recipient_context({"email": "info@polymers.pl"}),
            },
            "seller_catalogue": [],
        }
        legacy = {
            "contact": {"email": "info@polymers.pl", "identity_and_greeting": legacy_ig},
            "strategy": {"channel": "email", "gateway_mode": True},
        }
        merged = PROJ.merge_legacy(model_payload, legacy, lane="first_touch")
        self.assertEqual(merged["contact"]["identity_and_greeting"]["target_person_name"], "Anna Kowalska")
        self.assertTrue(merged["contact"]["identity_and_greeting"]["direct_to_person"])
        self.assertFalse(merged["strategy"]["gateway_mode"])

    def test_provider_writing_policy_and_quality_gate_direct_to_person(self):
        import provider_writing_policy as POL
        import communication_quality_gate as GATE
        text = POL.instructions("generate_initial_outreach_v1")
        self.assertIn("DIRECT-TO-PERSON PRIORITY", text)
        self.assertIn("target_person_name", text)
        snapshot = {"customer": {"name": "HTS"}, "applications": [{"term": "polymer", "source_ref_id": "e1"}], "products": [], "history": {}}
        decision = {"stage": "FIRST_TOUCH", "recipient_role": "sales_gateway", "direct_to_person": True}
        q = GATE.evaluate(
            snapshot,
            decision,
            {
                "subject": "Polymer additives supply",
                "body": "Dear David,\n\nWe supply polymer antioxidants and UV stabilizers for compounding lines in Asia and Europe. Would you be open to reviewing our specification sheet and price indication for your current grades?",
            },
        )
        self.assertNotIn("gateway_missing_procurement_referral", q["reasons"])

    def test_dirty_scraped_headings_multilingual_executives_and_suffixed_mailboxes(self):
        # Scraped navigation/section headings must never be accepted as person names
        for dirty in (
            "Industries We Serve",
            "Leadership Hetal Jhaveri",
            "Awards Exhibitions Infrastructure",
            "White Masterbatches",
        ):
            self.assertIsNone(I.person_name(dirty), f"should reject dirty heading: {dirty}")

        # Dirty heading in contacts must not override valid decision maker or trigger direct-to-person
        ctx_dirty_only = I.recipient_context(
            {"id": "CON-PUB", "name": "", "email": "info@norvick.invalid"},
            customer_contacts=[
                {"id": "CON-PUB", "name": "", "email": "info@norvick.invalid"},
                {"id": "CON-DIRTY", "name": "Industries We Serve", "role": "Company Director", "email": ""},
            ],
            company_name="Norvick",
        )
        self.assertIsNone(ctx_dirty_only["target_person_name"])
        self.assertFalse(ctx_dirty_only["direct_to_person"])

        # Multilingual executive roles (French, German, Italian) + suffixed company mailbox
        self.assertTrue(I.is_company_mailbox("halim-admin@halim-corp.com"))
        ctx_fr = I.recipient_context(
            {"id": "CON-FR-1", "name": "", "email": "info@unionplastique.invalid"},
            customer_contacts=[
                {"id": "CON-FR-1", "name": "", "email": "info@unionplastique.invalid"},
                {"id": "CON-FR-2", "name": "Mohammed LAZRAK", "role": "Le Président", "email": ""},
            ],
            company_name="UPM",
        )
        self.assertEqual(ctx_fr["target_person_name"], "Mohammed LAZRAK")
        self.assertTrue(ctx_fr["direct_to_person"])

        ctx_de = I.recipient_context(
            {"id": "CON-DE-1", "name": "", "email": "info@wagu-rubber.invalid"},
            customer_contacts=[
                {"id": "CON-DE-1", "name": "", "email": "info@wagu-rubber.invalid"},
                {"id": "CON-DE-2", "name": "Tobias Nonnast", "role": "Vertreten durch", "email": ""},
            ],
            company_name="WAGU Gummitechnik",
        )
        self.assertEqual(ctx_de["target_person_name"], "Tobias Nonnast")
        self.assertTrue(ctx_de["direct_to_person"])

        ctx_sg = I.recipient_context(
            {"id": "CON-SG-1", "name": "", "email": "halim-admin@halim-corp.com"},
            customer_contacts=[
                {"id": "CON-SG-1", "name": "", "email": "halim-admin@halim-corp.com"},
                {"id": "CON-SG-2", "name": "Yang Kim Lau", "role": "Managing Director", "email": ""},
            ],
            company_name="Halim Biotech",
        )
        self.assertEqual(ctx_sg["target_person_name"], "Yang Kim Lau")
        self.assertTrue(ctx_sg["direct_to_person"])

        # German feminine Geschäftsführerin, Spanish ventas@ + Representante Legal,
        # and "One-Stop" in scraped notes must not trigger false opt-out
        ctx_de_f = I.recipient_context(
            {"id": "CON-5", "name": "", "email": "info@hl-grosshandel.invalid"},
            customer_contacts=[
                {"id": "CON-5", "name": "", "email": "info@hl-grosshandel.invalid"},
                {"id": "CON-6", "name": "Helga Lochner", "role": "Geschäftsführerin", "email": ""},
            ],
            company_name="HL-Handelsgesellschaft mbH",
        )
        self.assertEqual(ctx_de_f["target_person_name"], "Helga Lochner")

        ctx_es = I.recipient_context(
            {"id": "CON-7", "name": "", "email": "ventas@utc-chile.invalid"},
            customer_contacts=[
                {"id": "CON-7", "name": "", "email": "ventas@utc-chile.invalid"},
                {"id": "CON-8", "name": "Francisco José Torres Lema", "role": "Representante Legal / Administrador Exclusivo", "email": ""},
            ],
            company_name="UTC Chile",
        )
        self.assertEqual(ctx_es["target_person_name"], "Francisco José Torres Lema")

        ctx_onestop = I.recipient_context(
            {"id": "CON-9", "name": "", "email": "info@dunwoody.invalid"},
            customer_contacts=[
                {"id": "CON-9", "name": "", "email": "info@dunwoody.invalid"},
                {"id": "CON-10", "name": "Mr Eugene Karall Jr", "role": "President", "email": "", "notes": "Your One-Stop Packaging Solution"},
            ],
            company_name="Dunwoody Booth Packaging",
        )
        self.assertEqual(ctx_onestop["target_person_name"], "Mr Eugene Karall Jr")

        # Must pick ONE single priority contact and reject dual-person greetings
        co_directors = [
            {"id": "CON-PUB", "name": "", "email": "info@soellner.invalid"},
            {"id": "CON-1", "name": "Mathias Söllner", "role": "Geschäftsführer", "email": ""},
            {"id": "CON-2", "name": "Andreas Söllner", "role": "Geschäftsführer", "email": ""},
        ]
        ctx_single = I.recipient_context(
            co_directors[0], customer_contacts=co_directors, company_name="Söllner GmbH"
        )
        self.assertEqual(ctx_single["target_person_name"], "Mathias Söllner")
        self.assertIn("NEVER address two or more people", ctx_single["greeting_advice"])
        self.assertEqual(
            I.review_greeting(
                co_directors[0],
                "Dear Mathias and Andreas,\n\nWe manufacture packaging.",
                customer_contacts=co_directors,
                company_name="Söllner GmbH",
            ),
            "multi_person_greeting_pick_single_priority_contact",
        )
        self.assertIsNone(
            I.review_greeting(
                co_directors[0],
                "Dear Mathias,\n\nWe manufacture packaging.",
                customer_contacts=co_directors,
                company_name="Söllner GmbH",
            )
        )
        # Named personal / CC reply with multiple recipients is not restricted by the public-mailbox rule
        self.assertIsNone(
            I.review_greeting(
                {"id": "CON-P", "name": "Anna Rossi", "email": "anna.rossi@example.invalid"},
                "Dear Anna and Mark,\n\nThank you for your reply.",
                stage="reply",
            )
        )

    def test_two_token_personal_email_research_name_extraction_and_advice(self):
        # Blank-name personal corporate mailbox gets explicit verification advice (never guess)
        ctx = I.recipient_context({"id": "CON-1", "name": None, "email": "marco.calzoni@elachem.com"})
        self.assertIn("first.last@domain", ctx["greeting_advice"])
        self.assertIn("verify", ctx["greeting_advice"].lower())
        self.assertIn("never guess", ctx["greeting_advice"].lower())

        # Corroborated full name in positive AI research is extracted cleanly
        verified = I.extract_verified_name_from_research(
            "marco.calzoni@elachem.com",
            {
                "status": "completed",
                "strategy": "Public records confirm Marco Calzoni is Procurement Director at Elachem.",
                "sources": [{"title": "Elachem Contacts", "summary": "Procurement: Marco Calzoni"}],
            },
        )
        self.assertEqual(verified, {"name": "Marco Calzoni", "source": "ai_provider_research"})

        # Negated or missing confirmation never fabricates a name
        self.assertIsNone(
            I.extract_verified_name_from_research(
                "marco.calzoni@elachem.com",
                {
                    "status": "completed",
                    "strategy": "无法核验 Marco Calzoni 是否为该邮箱持有人。",
                    "sources": [],
                },
            )
        )
        self.assertIsNone(
            I.extract_verified_name_from_research(
                "sales.team@elachem.com",
                {"status": "completed", "strategy": "Sales Team at Elachem", "sources": []},
            )
        )


