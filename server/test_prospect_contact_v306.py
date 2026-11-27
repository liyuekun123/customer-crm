"""Synthetic-only cross-lane recipient-purpose and contact evidence contract."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch
import db
import lanjing_contact_priority as P
import prospect_contact_service as PCS
import prospect_category_promotion_service as CATEGORY
import prospect_official_gateway_cache as CACHE
import prospect_contact_role_intelligence as RI
import agent_work_service as AWS
import crm_contact_research_service as CRS
import lanjing_procurement_contact_research_service as PR
import lanjing_contact_research_context as CTX
import email_followup_service as F

class V306Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c=db.get_conn(str(Path(self.tmp.name)/"synthetic.db"))
        db.init_db(self.c);self.addCleanup(self.c.close)
        self.c.execute("""INSERT INTO customers(id,name,domain,source_primary,owner_user_id,status)
             VALUES('CUS-SYN','Synthetic Polymer Industries','synthetic.example','Prospect Discovery','usr_alex','待开发')""")
        self.c.execute("""INSERT INTO prospect_candidates(id,company_name,domain,website,buyer_fit,country_validation_status,discovery_status)
             VALUES('PRO-SYN','Synthetic Polymer Industries','synthetic.example','https://synthetic.example','target_buyer','confirmed','discovered')""")
        self.c.commit()
    def prospect(self,email,name=None,title=None,role="unknown",gateway=True):
        return {"name":name,"job_title":title,"email":email,"role_type":role,"is_gateway":gateway,
                "source_type":"company_contact_page","source_url":"https://synthetic.example/contact",
                "source_text":f"{name or ''} {title or ''} {email}","confidence":0.99,"verification_status":"accepted"}
    def test_sales_cannot_enter_any_prospect_automatic_referral_path(self):
        for email in ("sales@synthetic.example","sales-team@synthetic.example","poinquiry@synthetic.example","export.sales@synthetic.example"):
            x=self.prospect(email,"Purchasing Desk","Procurement Manager","procurement")
            self.assertFalse(P.prospect_referral_eligible(x))
            self.assertFalse(CATEGORY.eligible_contact(x,"synthetic.example"))
            self.assertFalse(AWS._strict_auto_accept(x))
            self.assertFalse(PCS.assess_gateway(x,"synthetic.example")["is_gateway"])
            self.assertEqual(RI.role_evidence(x)["kind"],"excluded_referral_route")
            self.assertFalse(CRS._is_actionable_candidate(x))
        x=self.prospect("info@synthetic.example",role="general")
        self.assertTrue(CATEGORY.eligible_contact(x,"synthetic.example"))
    def test_cache_never_accepts_sales_disguised_as_unknown(self):
        p=dict(self.c.execute("SELECT * FROM prospect_candidates").fetchone())
        x=self.prospect("poinquiry@synthetic.example")
        x["verification_status"]="likely"
        self.c.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at)
             VALUES('E-SYN','PRO-SYN','website_page',?,?,?)""",(x["source_url"],"Synthetic Polymer Industries. Product Sales Inquiries: poinquiry@synthetic.example. Contact our company.",db.now_str()))
        self.assertIsNone(CACHE.proof(self.c,p,x))
    def test_primary_and_mx_cannot_make_sales_or_general_a_buyer(self):
        sale=self.prospect("sales@synthetic.example","Buyer","Procurement","procurement")
        sale.update(id="PC-SALES",is_primary=True,email_mx=1)
        info=self.prospect("info@synthetic.example","General","Office","general")
        info.update(id="PC-INFO",is_primary=True,email_mx=1)
        buyer=self.prospect("alice@synthetic.example","Alice Synthetic","Procurement Manager","procurement",False)
        buyer.update(id="PC-BUYER",email_mx=None)
        for item in (sale,info,buyer):PCS.upsert_contact(self.c,"PRO-SYN",item)
        opts=AWS._prospect_contact_options(self.c,"PRO-SYN","recommended")
        self.assertEqual([o["id"] for o in opts],["PC-BUYER","PC-INFO"])
        self.assertEqual(P.effective_prospect_role({"email":"info@synthetic.example","role_type":"procurement"}),"general")
    def test_original_card_wins_new_thread_and_existing_thread_remains(self):
        self.c.execute("UPDATE customers SET source_primary='Customer Intake' WHERE id='CUS-SYN'")
        self.c.execute("""INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,notes,created_at,updated_at)
             VALUES('INT-SYN','usr_alex','business_card','synthetic-card','created_hold','CUS-SYN',?,?,?)""",
             ("名片资料\n候选联系人：姓名：Alice Synthetic；岗位：Technical Services；邮箱：alice@synthetic.example",db.now_str(),db.now_str()))
        self.c.execute("""INSERT INTO contacts(id,customer_id,name,role,email,source,verify_result,email_mx)
             VALUES('CON-CARD','CUS-SYN','Alice Synthetic','Technical Services','alice@synthetic.example','Customer Intake business card:INT-SYN','待核验',NULL)""")
        self.c.execute("""INSERT INTO contacts(id,customer_id,name,role,email,source,verify_result,email_mx,verified_at,is_primary)
             VALUES('CON-NEW','CUS-SYN','Purchasing Department','Purchasing','purchasing@synthetic.example','Agent官网研究:https://synthetic.example/contact','通过',1,?,1)""",(db.now_str(),))
        card=dict(self.c.execute("SELECT * FROM contacts WHERE id='CON-CARD'").fetchone())
        self.assertTrue(P.original_card_route(self.c,"CUS-SYN",card))
        self.assertEqual(F._pick_contact(self.c,"CUS-SYN")[0]["id"],"CON-CARD")
        c=dict(self.c.execute("SELECT * FROM customers WHERE id='CUS-SYN'").fetchone())
        self.assertEqual(CTX.compact_context(self.c,c)["known_contacts"][0]["contact_id"],"CON-CARD")
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,status,subject,body_text,smtp_message_id,sent_at)
             VALUES('EML-SYN','CUS-SYN','CON-NEW','purchasing@synthetic.example','sent','Synthetic','Hello','<synthetic@example.com>',?)""",(db.now_str(),))
        self.assertEqual(F._pick_contact(self.c,"CUS-SYN",preserve_sent_thread=True)[0]["id"],"CON-NEW")
    def test_named_without_mail_is_saved_once_but_not_email_route(self):
        lead=self.prospect(None,"Alice Synthetic","Procurement Manager","procurement",False)
        lead["source_text"]="Alice Synthetic · Procurement Manager"
        payload={"website":"https://synthetic.example","contact_research_status":"contact_found",
                 "contacts":[lead],"pages":[],"errors":[]}
        for _ in range(2):
            result=CRS.research_customer_contacts(self.c,"CUS-SYN",research_fn=lambda *a:payload,allow_official_referral=True)
            self.assertEqual(result["actionable_email_route_count"],0)
        self.assertEqual(self.c.execute("SELECT count(*) FROM contacts WHERE customer_id='CUS-SYN'").fetchone()[0],1)
        self.assertIsNone(self.c.execute("SELECT email FROM contacts WHERE customer_id='CUS-SYN'").fetchone()[0])
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_unknown_or_mismatched_company_domain_is_not_contact_proof(self):
        customer={"name":"Synthetic Polymer Industries","domain":"synthetic.example","country":"India"}
        captured=[]
        with mock.patch.object(PR,"_safe_url",return_value=True):
            result=PR.investigate(customer,search_fn=lambda *_:[],
            fetch_fn=lambda url:"Unrelated Company Limited. Alice Stranger Procurement Manager alice@synthetic.example",
            provider_fn=lambda payload:captured.append(payload) or {"contacts":[]},
            research_context={"customer_id":"CUS-SYN","known_contacts":[],"existing_source_urls":[]})
        self.assertFalse(result["has_procurement_candidate"])
        self.assertFalse(result["findings"])
        self.assertFalse(captured[0]["public_company"]["stored_domain_identity_corroborated"])
    def test_shared_sales_or_procurement_alias_not_personal_mailbox(self):
        customer={"name":"Synthetic Polymer Industries","domain":"synthetic.example"}
        for local in ("sales-team","poinquiry","purchase","info"):
            email=local+"@synthetic.example"
            body="Synthetic Polymer Industries. Alice Synthetic Procurement Manager "+email
            with mock.patch.object(PR,"_safe_url",return_value=True):
                row=PR._independently_supported_ai_person(body,customer,"https://synthetic.example/contact",
                    {"name":"Alice Synthetic","job_title":"Procurement Manager","email":email})
            self.assertIsNotNone(row)
            self.assertIsNone(row["email"])
    def test_no_company_cross_assignment_from_directory_page(self):
        customer={"name":"Synthetic Polymer Industries","domain":"synthetic.example"}
        body="Synthetic Polymer Industries. "+("Unrelated directory records. "*45)+"Alice Stranger Purchasing Manager alice@other.example"
        self.assertFalse(PR._extract_name_role_pairs(body,customer,"https://directory.example/member",fetched=True,category="association_roster"))
