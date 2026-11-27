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
