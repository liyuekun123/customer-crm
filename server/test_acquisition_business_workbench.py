"""Business acquisition funnel is not the count of engineering experiments."""
import datetime as dt
import sqlite3
import unittest

import db
import acquisition_business_workbench as BW
import agent_work_service as AWS
import prospect_identity_risk as ID


class BusinessPipelineTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        stamp=db.now_str()
        rows=(
            ("PRO-BIZ-1","Real Polymer Compounding","realpolymer.example","discovered",0),
            ("PRO-BIZ-2","Distribuzione Materie Plastiche in Italia","arcoplexgroup.it","discovered",1),
            ("PRO-BIZ-3","Merick Polymers","merickpoly.example","on_hold",2),
            ("PRO-BIZ-4","Export Buyer Ltd","examplebuyer.test","promoted_to_crm",1),
            ("PRO-BIZ-5","Unrelated Example Ltd","unrelated.test","rejected",0),
        )
        for cid,name,domain,status,attempts in rows:
            self.conn.execute(
                """INSERT INTO prospect_candidates(
                   id,company_name,country,domain,website,buyer_fit,
                   country_validation_status,discovery_status,
                   contact_research_attempts,created_at,updated_at)
                   VALUES(?,?,'Italy',?,?,'target_buyer','confirmed',?,?,?,?)""",
                (cid,name,domain,"https://"+domain,status,attempts,stamp,stamp),
            )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,email,role_type,is_gateway,source_type,source_url,
               verification_status,confidence,created_at,updated_at)
               VALUES('BC-1','PRO-BIZ-1','procurement@realpolymer.example','procurement',
                 1,'company_contact_page','https://realpolymer.example/contact',
                 'accepted',0.93,?,?)""",(stamp,stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('BE-1','PRO-BIZ-1','website_page',
                 'https://realpolymer.example/',
                 'Real Polymer Compounding produces compound plastics and custom masterbatch',
                 ?)""",(stamp,),
        )
        self.conn.commit()

    def test_compact_preserves_all_dashboard_fields_and_skips_only_mature_cohort(self):
        from unittest.mock import patch
        now=dt.datetime.now()
        full=BW.report(self.conn,now=now)
        with patch("acquisition_autonomy_audit.COHORT.report",side_effect=AssertionError("unused cohort must not run")):
            compact=BW.report(self.conn,now=now,compact=True)
        self.assertIn("mature_cohort_v3",full["autonomous_acquisition_audit"])
        self.assertNotIn("mature_cohort_v3",compact["autonomous_acquisition_audit"])
        full["autonomous_acquisition_audit"].pop("mature_cohort_v3")
        self.assertEqual(full,compact)

    def test_funnel_disjoint_customer_and_mail_population(self):
        data=BW.report(self.conn)
        h=data["headline"]
        self.assertEqual(h["discoveries_total"],5)
        self.assertEqual(h["active_research"],2)
        self.assertEqual(h["category_human_review"],1)
        self.assertEqual(h["ready_to_check"],0)
        self.assertEqual(h["held_for_evidence"],1)
        self.assertEqual(h["promoted_to_crm"],1)
        self.assertEqual(h["rejected"],1)
        self.assertTrue(data["safety"]["cohorts_not_combined"])
        self.assertEqual(data["mail_crm"]["sent"],0)
        self.assertEqual(data["discovery_outreach"]["promoted_customers"],0)
        self.assertEqual(data["discovery_outreach"]["promoted_customer_sent"],0)
        self.assertEqual(sum(data["stages"].values()),5)

    def test_promoted_funnel_uses_real_reply_and_bounce_events(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-BIZ-4','Export Buyer Ltd','样品/报价中',?,?)""",
            (stamp,stamp),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id='CUS-BIZ-4' WHERE id='PRO-BIZ-4'"
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,created_at,updated_at)
               VALUES('EML-BIZ-4','CUS-BIZ-4','buyer@example.test','First touch','Hello',
                 'sent','approved','2026-10-20 09:00:00','2026-10-20 09:01:00')"""
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject)
               VALUES('EVT-BIZ-OUT','CUS-BIZ-4','email','out','首轮开发',
                      '2026-10-20 09:01:00','First touch')"""
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject)
               VALUES('EVT-BIZ-BOUNCE','CUS-BIZ-4','email','in','退信',
                      '2026-10-20 09:02:00','Returned: First touch')"""
        )
        before=BW.report(self.conn)["discovery_outreach"]
        self.assertEqual(before["promoted_customer_sent"],1)
        self.assertEqual(before["promoted_customer_bounced"],1)
        self.assertEqual(before["promoted_customer_bounce_pending"],1)
        self.assertEqual(before["promoted_customer_with_real_reply"],0)
        self.assertEqual(before["customers"][0]["outreach_status"],"退信待核查")
        # A later outbound attempt clears the pending-bounce flag, but never
        # erases the historical bounce. A genuine inquiry remains visible even
        # after the customer has advanced beyond the literal "已回复" status.
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,subject)
               VALUES('EVT-BIZ-FOLLOWUP','CUS-BIZ-4','email','out','跟进',
                      '2026-10-21 09:00:00','Follow-up')"""
        )
        self.conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,intent,occurred_at_bj,subject)
               VALUES('EVT-BIZ-REPLY','CUS-BIZ-4','email','in','客户回复','询价',
                      '2026-10-21 09:30:00','Inquiry')"""
        )
        after=BW.report(self.conn)["discovery_outreach"]
        self.assertEqual(after["promoted_customer_with_real_reply"],1)
        self.assertEqual(after["promoted_customer_with_business_reply"],1)
        self.assertEqual(after["promoted_customer_bounced"],1)
        self.assertEqual(after["promoted_customer_bounce_pending"],0)
        self.assertEqual(after["customers"][0]["outreach_status"],"客户有真实回复")

    def test_automatic_reply_and_bounce_are_not_counted_as_real_reply(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-BIZ-4','Export Buyer Ltd','已回复',?,?)""",
            (stamp,stamp),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id='CUS-BIZ-4' WHERE id='PRO-BIZ-4'"
        )
        for eid,event_type,intent in (
            ("EVT-AUTO","客户回复","自动回复"),
            ("EVT-VACATION","客户回复","休假中"),
            ("EVT-SPAM","客户回复","无关推销"),
            ("EVT-BOUNCE","退信",None),
        ):
            self.conn.execute(
                """INSERT INTO events(id,customer_id,channel,direction,event_type,intent,occurred_at_bj)
                   VALUES(?,'CUS-BIZ-4','email','in',?,?,?)""",
                (eid,event_type,intent,stamp),
            )
        data=BW.report(self.conn)["discovery_outreach"]
        self.assertEqual(data["promoted_customer_replied_status"],1)
        self.assertEqual(data["promoted_customer_with_real_reply"],0)
        self.assertEqual(data["promoted_customer_with_business_reply"],0)
        self.assertEqual(data["promoted_customer_bounced"],1)
        self.assertEqual(data["promoted_customer_bounce_pending"],1)

    def test_waiting_approval_is_not_hidden_by_an_older_sent_email(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-BIZ-4','Export Buyer Ltd','已发邮件',?,?)""",
            (stamp,stamp),
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET crm_customer_id='CUS-BIZ-4' WHERE id='PRO-BIZ-4'"
        )
        for eid,status,approval in (
            ("EML-BIZ-OLD","sent","approved"),
            ("EML-BIZ-NEW","awaiting_approval","awaiting_approval"),
        ):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,created_at,updated_at)
                   VALUES(?,'CUS-BIZ-4','buyer@example.test','Subject','Hello',?,?,?,?)""",
                (eid,status,approval,stamp,stamp),
            )
        data=BW.report(self.conn)["discovery_outreach"]
        self.assertEqual(data["promoted_customer_sent"],1)
        self.assertEqual(data["promoted_customer_waiting_approval"],1)
        self.assertEqual(data["customers"][0]["outreach_status"],"待审批")

    def test_sales_desk_is_research_evidence_not_review_ready(self):
        self.conn.execute("UPDATE prospect_contacts SET email='sales@realpolymer.example',role_type='unknown' WHERE id='BC-1'")
        self.conn.commit()
        data=BW.report(self.conn)
        self.assertEqual(data["headline"]["category_human_review"],0)
        item=next(x for x in data["most_actionable"] if x["id"]=="PRO-BIZ-1")
        self.assertEqual(item["state"],"active_research")
        # No deletion or automatic DNC mutation of the observed contact.
        self.assertEqual(self.conn.execute("SELECT verification_status FROM prospect_contacts WHERE id='BC-1'").fetchone()[0],"accepted")

    def test_action_order_places_active_category_before_hold(self):
        actions=BW.report(self.conn)["most_actionable"]
        self.assertEqual(actions[0]["id"],"PRO-BIZ-1")
        self.assertEqual(actions[0]["state"],"category_review")
        self.assertNotIn("PRO-BIZ-4",[x["id"] for x in actions])
        self.assertIn("PRO-BIZ-3",[x["id"] for x in actions])

    def test_seo_title_is_never_a_development_company(self):
        self.assertTrue(ID.needs_repair("Distribuzione Materie Plastiche in Italia","arcoplexgroup.it"))
        self.assertTrue(ID.needs_repair("Search News Contact Welcome VJCHEM Group JSC","vjchem.example"))
        self.assertFalse(ID.needs_repair("Real Polymer Compounding","realpolymer.example"))
        risky={
            "company_name":"Distribuzione Materie Plastiche in Italia",
            "domain":"arcoplexgroup.it","discovery_status":"discovered",
            "buyer_fit":"target_buyer","country_validation_status":"confirmed",
            "contact_research_attempts":1,
            "v2_score":{"total_score":78,"product_score":20,"industry_score":20},
            "contact_summary":{"accepted_gateway":1,"accepted_relevant":0},
            "qg03_exact_grade_preflight":True,
        }
        self.assertEqual(AWS._review_lane(risky),"identity_repair")
        self.assertEqual(BW.report(self.conn)["stages"]["identity"],1)

    def test_today_page_defaults_to_sales_flow_not_version_tiles(self):
        from pathlib import Path
        web=(Path(__file__).parent.parent/"web"/"app.js").read_text()
        self.assertIn('id="todayBusinessPipeline"',web)
        self.assertIn('id="todayAcquisitionEngineDiagnostics"',web)
        self.assertIn('api("/api/daily-acquisition/workbench?compact=1")',web)
        self.assertIn('url:todayEngineExpanded?url:null',web)
        self.assertIn('data-business-all-prospects',web)
        self.assertIn('data-business-review-open',web)
        self.assertIn('data-business-customer-open',web)
        self.assertIn('data-today-view="approvals"',web)
        self.assertIn('if(diag)diag.open=true',web)
        self.assertIn('if(review)review.open=true',web)
        self.assertIn('promoted_customer_with_real_reply',web)
        self.assertIn('promoted_customer_bounce_pending',web)
        self.assertIn('邮件已发出（未确认送达）',web)
        self.assertNotIn('已回复 <b>${Number(businessPipeline.discovery_outreach?.promoted_customer_replied_status',web)


if __name__=="__main__":
    unittest.main()
