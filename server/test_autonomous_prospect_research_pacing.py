"""CRM's own evidence drives routing. No real prospect network calls."""
import datetime
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import agent_work_service as AGENT


class AutonomousProspectResearchPacingTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path=os.path.join(self.folder.name,"autonomous-tests.db")
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.now=db.now_str()
        self.cid="PRO-MOCK-ROUTE"
        self.company_domain="polymermade.example"
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,buyer_fit,
               country_validation_status,discovery_status,
               contact_research_attempts,last_contact_research_at,
               review_priority,created_at,updated_at)
               VALUES(?,'Polymer Made Co Ltd','Thailand',?,
               'https://polymermade.example','target_buyer','confirmed',
               'discovered',1,?,74,?,?)""",
            (self.cid,self.company_domain,self.now,self.now,self.now),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('MOCK-EVIDENCE',?,'website_page',
               'https://polymermade.example/overview',
               'Polymer Made Co Ltd is a plastics compounder with manufacturing and testing capabilities for polypropylene and polyethylene films.',?)""",
            (self.cid,self.now),
        )
        self.conn.commit()

    def add_official_contact(self,*,email="info@polymermade.example",
                             source="https://polymermade.example/contact"):
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,email,source_url,source_type,
               role_type,is_gateway,verification_status,created_at,updated_at)
               VALUES('C-MOCK',?,? ,?,'company_contact_page','general',1,
                 'accepted',?,?)""",
            (self.cid,email,source,self.now,self.now),
        )
        self.conn.commit()

    def item(self):
        p=dict(self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?",(self.cid,),
        ).fetchone())
        p.update({
            "v2_score":{"total_score":34,"product_score":0,"industry_score":15},
            "contact_summary":{"accepted_relevant":0,"accepted_gateway":0},
        })
        return p

    def projected(self):
        def read_db():
            return db.get_conn(self.path)
        with (
            patch.object(AGENT,"get_conn",side_effect=read_db),
            patch.object(AGENT.RD,"list_prospects",
                         return_value={"items":[self.item()]}),
            patch.object(AGENT.QG08,"plan",side_effect=lambda conn,items:items),
        ):
            return AGENT._prospect_items()

    def test_accepted_company_email_handoffs_to_automated_category_evidence(self):
        self.add_official_contact()
        projected=self.projected()
        self.assertEqual(projected[0]["category_evidence_handoff"],
                         "category_evidence_wait")
        self.assertEqual(projected[0]["agent_state"],"category_evidence_wait")
        with patch.object(AGENT,"_prospect_items",return_value=projected), (
                patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path))):
            queue=AGENT.queue_snapshot()
        self.assertEqual(queue["counts"]["auto"],0)
        self.assertEqual(queue["counts"]["human"],0)
        self.assertEqual(queue["counts"]["category_evidence_wait"],1)
        self.assertEqual(queue["counts"]["review_backlog"],0)
        self.assertEqual(self.conn.execute(
            "SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",
            (self.cid,),
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_real_company_offering_yields_human_category_review_not_auto_draft(self):
        self.add_official_contact()
        self.conn.execute(
            """UPDATE prospect_evidence SET source_url='https://polymermade.example/products/uv',
            raw_text='Our products: We manufacture UV Stabilizer Masterbatch for polypropylene films. We offer polymer additives and formulation advice to our plastic extrusion customers worldwide, with long-term quality control systems.'
            WHERE id='MOCK-EVIDENCE'""",
        )
        self.conn.commit()
        items=self.projected()
        self.assertEqual(items[0]["agent_state"],"category_review")
        self.assertEqual(items[0]["category_evidence_handoff"],"category_review")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_wrong_domain_email_does_not_claim_official_handoff(self):
        self.add_official_contact(email="info@other.example")
        items=self.projected()
        self.assertIsNone(items[0]["category_evidence_handoff"])
        self.assertEqual(items[0]["agent_state"],"research_cooldown")

    def test_cached_discovery_contact_is_verified_by_agent_without_fetch(self):
        self.add_official_contact()
        self.conn.execute(
            """UPDATE prospect_contacts SET
                 verification_status='likely',confidence=0.70,
                 role_type='general',source_text='Contact: info@polymermade.example'
               WHERE id='C-MOCK'"""
        )
        self.conn.commit()
        def confirm(candidate_id,contact_id):
            self.assertEqual(candidate_id,self.cid)
            self.assertEqual(contact_id,"C-MOCK")
            self.conn.execute(
                "UPDATE prospect_contacts SET verification_status='accepted' WHERE id=?",
                (contact_id,),
            )
            self.conn.commit()
            return {"ok":True,"contact":{"id":contact_id}}
        with (patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
              patch.object(AGENT.RD,"accept_prospect_contact",side_effect=confirm)):
            accepted=AGENT._reuse_discovery_verified_gateway(self.cid)
        self.assertEqual(accepted,["C-MOCK"])
        self.assertEqual(self.conn.execute(
            "SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",
            (self.cid,),
        ).fetchone()[0],1)
        self.assertEqual(self.projected()[0]["agent_state"],"category_evidence_wait")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_cached_contact_is_immediately_queued_despite_six_hour_research_cooldown(self):
        self.add_official_contact()
        self.conn.execute(
            """UPDATE prospect_contacts SET verification_status='likely',
               confidence=0.70,role_type='general',
               source_text='Enquiries info@polymermade.example'
               WHERE id='C-MOCK'"""
        )
        self.conn.commit()
        projected=self.projected()
        self.assertEqual(projected[0]["agent_state"],"cached_channel_verification")
        self.assertEqual(projected[0]["cached_official_channel_ids"],["C-MOCK"])
        with (patch.object(AGENT,"_prospect_items",return_value=projected),
              patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path))):
            queue=AGENT.queue_snapshot()
        self.assertEqual(queue["counts"]["cached_channel_verification"],1)
        self.assertEqual(queue["counts"]["auto"],1)
        self.assertEqual(queue["counts"]["human"],0)
        self.assertEqual(queue["counts"]["research_cooldown"],0)
        self.assertEqual(queue["counts"]["review_backlog"],0)

    def test_autonomous_cached_channel_lane_verifies_without_network_or_extra_attempt(self):
        self.add_official_contact()
        self.conn.execute(
            """UPDATE prospect_contacts SET verification_status='likely',
               confidence=0.70,role_type='general',
               source_text='Enquiries info@polymermade.example'
               WHERE id='C-MOCK'"""
        )
        self.conn.commit()
        def accept(candidate_id,contact_id):
            self.assertEqual(candidate_id,self.cid)
            self.conn.execute(
                "UPDATE prospect_contacts SET verification_status='accepted' WHERE id=?",
                (contact_id,),
            )
            self.conn.commit()
            return {"contact":{"id":contact_id}}
        with (
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
            patch.object(AGENT.RD,"list_prospects",
                         side_effect=lambda limit=500:{"items":[self.item()]}),
            patch.object(AGENT.QG08,"plan",side_effect=lambda conn,items:items),
            patch.object(AGENT.RD,"accept_prospect_contact",side_effect=accept),
            patch.object(AGENT,"_research",side_effect=AssertionError("no external research")),
        ):
            out=AGENT._process_research_only_unlocked(
                limit=1,actor="daily_acquisition",
            )
            after=AGENT.queue_snapshot()
        self.assertEqual(out["summary"]["selected"],1)
        self.assertEqual(out["summary"]["errors"],0)
        self.assertEqual(out["results"][0]["research"]["website_requests"],0)
        self.assertEqual(out["results"][0]["research"]["accepted_contact_ids"],["C-MOCK"])
        self.assertEqual(after["counts"]["cached_channel_verification"],0)
        self.assertEqual(after["counts"]["category_evidence_wait"],1)
        self.assertEqual(self.conn.execute(
            "SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",
            (self.cid,),
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_cached_verification_requires_published_https_same_domain_and_active_buyer(self):
        self.add_official_contact()
        self.conn.execute(
            """UPDATE prospect_contacts SET verification_status='likely',
               confidence=0.70,role_type='general',
               source_text='info@polymermade.example'
               WHERE id='C-MOCK'"""
        )
        self.conn.commit()
        cases=[
            ("source_url","http://polymermade.example/contact"),
            ("source_url","https://other.example/contact"),
            ("email","info@other.example"),
            ("source_text","Company contact form"),
            ("confidence",0.30),
        ]
        for column,value in cases:
            old=self.conn.execute(
                f"SELECT {column} FROM prospect_contacts WHERE id='C-MOCK'"
            ).fetchone()[0]
            self.conn.execute(
                f"UPDATE prospect_contacts SET {column}=? WHERE id='C-MOCK'",
                (value,),
            )
            self.conn.commit()
            self.assertNotEqual(self.projected()[0]["agent_state"],
                                "cached_channel_verification",(column,value))
            self.conn.execute(
                f"UPDATE prospect_contacts SET {column}=? WHERE id='C-MOCK'",
                (old,),
            )
            self.conn.commit()
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold' WHERE id=?",
            (self.cid,),
        )
        self.conn.commit()
        self.assertNotEqual(self.projected()[0]["agent_state"],"cached_channel_verification")

    def test_cached_contact_handoff_skips_second_research_worker_fetch(self):
        first={
            "auto":[{"state":"deep_research","source_ref":self.cid,
                     "kind":"prospect_research"}],"counts":{"auto":1},
        }
        second={"auto":[],"counts":{"auto":0}}
        with (
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
            patch.object(AGENT,"queue_snapshot",side_effect=[first,second]),
            patch.object(AGENT,"_reuse_discovery_verified_gateway",
                         return_value=["C-MOCK"]),
            patch.object(AGENT,"_prospect_items",
                         return_value=[{"id":self.cid,
                                        "agent_state":"category_evidence_wait"}]),
            patch.object(AGENT,"_research",
                         side_effect=AssertionError("No new website fetch")),
        ):
            result=AGENT._process_research_only_unlocked(
                limit=1,states={"deep_research"},actor="daily_acquisition",
            )
        self.assertEqual(result["summary"]["selected"],1)
        self.assertEqual(result["summary"]["errors"],0)
        self.assertEqual(
            result["results"][0]["research"]["action"],
            "cached_company_contact_verified",
        )
        self.assertEqual(result["results"][0]["research"]["website_requests"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_cached_same_domain_channel_cannot_bypass_country_or_hold(self):
        self.add_official_contact()
        self.conn.execute(
            """UPDATE prospect_contacts SET
                verification_status='likely',confidence=0.70,
                source_text='info@polymermade.example' WHERE id='C-MOCK'"""
        )
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold' WHERE id=?",
            (self.cid,),
        )
        self.conn.commit()
        with (
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
            patch.object(AGENT.RD,"accept_prospect_contact",
                         side_effect=AssertionError("hold cannot be released")),
        ):
            self.assertEqual(AGENT._reuse_discovery_verified_gateway(self.cid),[])
        self.conn.execute(
            """UPDATE prospect_candidates
                 SET discovery_status='discovered',
                     country_validation_status='likely' WHERE id=?""",
            (self.cid,),
        )
        self.conn.commit()
        with patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            self.assertEqual(AGENT._reuse_discovery_verified_gateway(self.cid),[])

    def _add_unnamed_official_mailbox(self,*,page_text=None):
        email="business@polymermade.example"
        self.conn.execute(
            """INSERT INTO prospect_contacts(
               id,candidate_id,email,source_url,source_type,role_type,
               confidence,verification_status,is_gateway,source_text,created_at,updated_at)
               VALUES('C-UNNAMED',? ,?,'https://polymermade.example/contact',
               'company_contact_page','unknown',0.70,'likely',0,?,?,?)""",
            (self.cid,email,"Public enquiries business@polymermade.example",
             self.now,self.now),
        )
        text=page_text if page_text is not None else (
            "Polymer Made Co Ltd makes polymer compounds for film extrusion. "
            "Our technical and production teams welcome business introductions. "
            "Please contact business@polymermade.example for general company enquiries. "
            "We serve various packaging and industrial plastics markets."
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('E-UNNAMED',?,'website_page',
                 'https://polymermade.example/contact',?,?)""",
            (self.cid,text,self.now),
        )
        self.conn.commit()

    def test_saved_official_unknown_role_email_becomes_general_referral_not_buyer(self):
        self._add_unnamed_official_mailbox()
        before=self.conn.total_changes
        readiness=AGENT.QG03.report(self.conn)
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual(readiness["stage_counts"]["active_official_page_without_accepted_email"],1)
        self.assertEqual(readiness["stage_counts"]["active_cached_official_general_gateway_ready"],1)
        self.assertEqual(self.projected()[0]["agent_state"],"cached_channel_verification")
        with (
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
            patch.object(AGENT.RD,"accept_prospect_contact",
                         side_effect=AssertionError("not a human approval endpoint")),
            patch.object(AGENT,"_research",side_effect=AssertionError("no network")),
        ):
            verified=AGENT._reuse_discovery_verified_gateway(self.cid)
        self.assertEqual(verified,["C-UNNAMED"])
        row=self.conn.execute(
            "SELECT * FROM prospect_contacts WHERE id='C-UNNAMED'"
        ).fetchone()
        self.assertEqual(row["verification_status"],"accepted")
        self.assertEqual(row["role_type"],"unknown")
        self.assertEqual(row["is_gateway"],1)
        self.assertIn("not human approval",row["verification_reason"])
        self.assertIn("general referral only",row["gateway_reason"])
        self.assertEqual(self.projected()[0]["agent_state"],"category_evidence_wait")
        self.assertEqual(
            AGENT.QG03.report(self.conn)["stage_counts"].get(
                "active_cached_official_general_gateway_ready",0
            ),0
        )
        self.assertEqual(self.conn.execute(
            "SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",
            (self.cid,),
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_saved_page_without_exact_mailbox_does_not_verify_unknown_role(self):
        self._add_unnamed_official_mailbox(
            page_text="Polymer Made Co Ltd manufactures polymer compounds "
            "for industrial and packaging use. Contact us through the enquiry form."
        )
        self.assertNotEqual(self.projected()[0]["agent_state"],"cached_channel_verification")
        with patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            self.assertEqual(AGENT._reuse_discovery_verified_gateway(self.cid),[])
        row=self.conn.execute(
            "SELECT verification_status,is_gateway FROM prospect_contacts WHERE id='C-UNNAMED'"
        ).fetchone()
        self.assertEqual(row["verification_status"],"likely")
        self.assertEqual(row["is_gateway"],0)

    def test_unknown_role_cached_contact_cannot_bypass_country_or_hold(self):
        self._add_unnamed_official_mailbox()
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold' WHERE id=?",
            (self.cid,),
        )
        self.conn.commit()
        with patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            self.assertEqual(AGENT._reuse_discovery_verified_gateway(self.cid),[])
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='discovered',"
            "country_validation_status='likely' WHERE id=?",(self.cid,),
        )
        self.conn.commit()
        with patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            self.assertEqual(AGENT._reuse_discovery_verified_gateway(self.cid),[])
        self.assertEqual(self.conn.execute(
            "SELECT is_gateway FROM prospect_contacts WHERE id='C-UNNAMED'"
        ).fetchone()[0],0)

    def test_explicit_official_technical_department_email_is_referral_not_named_buyer(self):
        self._add_unnamed_official_mailbox()
        self.conn.execute(
            """UPDATE prospect_contacts SET email='technical@polymermade.example',
               source_text='Technical enquiries technical@polymermade.example',
               role_type='technical' WHERE id='C-UNNAMED'"""
        )
        self.conn.execute(
            """UPDATE prospect_evidence SET raw_text='Polymer Made Co Ltd is a
            polymer manufacturer supplying films and packaging compounds. Technical
            inquiries: technical@polymermade.example. The company provides
            technical and commercial application assistance for polymer processors.'
            WHERE id='E-UNNAMED'"""
        )
        self.conn.commit()
        self.assertEqual(self.projected()[0]["agent_state"],"cached_channel_verification")
        before=self.conn.total_changes
        read=AGENT.QG03.report(self.conn)
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual(read["stage_counts"]["active_cached_official_department_gateway_ready"],1)
        with (
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
            patch.object(AGENT.RD,"accept_prospect_contact",
                         side_effect=AssertionError("not an ordinary buyer-role autoaccept")),
            patch.object(AGENT,"_research",side_effect=AssertionError("no network")),
        ):
            verified=AGENT._reuse_discovery_verified_gateway(self.cid)
        self.assertEqual(verified,["C-UNNAMED"])
        row=self.conn.execute("SELECT * FROM prospect_contacts WHERE id='C-UNNAMED'").fetchone()
        self.assertEqual(row["role_type"],"unknown")
        self.assertEqual(row["is_gateway"],1)
        self.assertIn("technical department mailbox",row["gateway_reason"])
        self.assertEqual(row["verification_status"],"accepted")
        self.assertEqual(self.projected()[0]["agent_state"],"category_evidence_wait")
        self.assertEqual(self.conn.execute(
            "SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",
            (self.cid,),
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_department_role_guess_or_cross_domain_source_cannot_be_autoverified(self):
        self._add_unnamed_official_mailbox()
        self.conn.execute(
            """UPDATE prospect_contacts SET email='technical@polymermade.example',
               role_type='procurement',source_text='technical@polymermade.example'
               WHERE id='C-UNNAMED'"""
        )
        self.conn.execute(
            """UPDATE prospect_evidence SET raw_text='This industrial company
            supplies additives and provides technical@polymermade.example
            for technical inquiries, with polymer blending and quality.'
            WHERE id='E-UNNAMED'"""
        )
        self.conn.commit()
        self.assertEqual(self.projected()[0]["agent_state"],"research_cooldown")
        self.conn.execute(
            "UPDATE prospect_contacts SET role_type='technical',"
            "source_url='https://outside.example/contact' WHERE id='C-UNNAMED'"
        )
        self.conn.commit()
        self.assertNotEqual(self.projected()[0]["agent_state"],"cached_channel_verification")

    def test_first_pass_has_cooldown_and_second_pass_due_later(self):
        p=self.item()
        self.assertEqual(AGENT._review_lane(p),"research_cooldown")
        p["last_contact_research_at"]=(datetime.datetime.now()-
             datetime.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(AGENT._review_lane(p),"deep_research")
        p["last_contact_research_at"]=self.now
        p["fresh_official_evidence_since_research"]=True
        self.assertEqual(AGENT._review_lane(p),"deep_research")

    def test_qg03_country_action_overrides_stale_high_score_recommendation(self):
        p=self.item()
        p.update({
            "country_validation_status":"likely",
            "contact_research_attempts":0,
            "qg03_next_action":"verify_country",
            "v2_score":{"total_score":90,"product_score":40,"industry_score":30},
            "contact_summary":{"accepted_relevant":1,"accepted_gateway":0},
        })
        self.assertEqual(AGENT._state(p),"review")
        self.assertEqual(AGENT._review_lane(p),"deep_research")
        p["contact_research_attempts"]=1
        p["last_contact_research_at"]=self.now
        self.assertEqual(AGENT._review_lane(p),"research_cooldown")
        p["contact_research_attempts"]=2
        p["qg03_next_action"]="country_verification_exhausted"
        self.assertEqual(AGENT._review_lane(p),"country_verification_exhausted")

    def test_country_mismatch_is_held_for_review_not_automatically_researched(self):
        p=self.item()
        p.update({
            "country_validation_status":"mismatch",
            "qg03_next_action":"country_mismatch_review",
            "contact_research_attempts":0,
        })
        self.assertEqual(AGENT._state(p),"review")
        self.assertEqual(AGENT._review_lane(p),"country_mismatch_review")

    def test_country_gap_is_visible_as_executable_next_action_and_budget_exhaustion_is_not_auto(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET country_validation_status='likely',contact_research_attempts=0 WHERE id=?",
            (self.cid,),
        )
        self.conn.commit()
        projected=self.projected()
        self.assertEqual(projected[0]["qg03_next_action"],"verify_country")
        self.assertEqual(projected[0]["agent_state"],"deep_research")
        with (
            patch.object(AGENT,"_prospect_items",return_value=projected),
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
        ):
            snap=AGENT.queue_snapshot()
        row=next(x for x in snap["auto"] if x["source_ref"]==self.cid)
        self.assertIn("优先核验目标国家",row["next_action"])
        self.assertEqual(snap["counts"]["deep_research"],1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

        self.conn.execute(
            "UPDATE prospect_candidates SET contact_research_attempts=2 WHERE id=?",
            (self.cid,),
        )
        self.conn.commit()
        projected=self.projected()
        self.assertEqual(projected[0]["qg03_next_action"],"country_verification_exhausted")
        self.assertEqual(projected[0]["agent_state"],"country_verification_exhausted")
        with (
            patch.object(AGENT,"_prospect_items",return_value=projected),
            patch.object(AGENT,"get_conn",side_effect=lambda:db.get_conn(self.path)),
        ):
            snap=AGENT.queue_snapshot()
        self.assertEqual(snap["counts"]["country_verification_exhausted"],1)
        self.assertFalse(any(x["source_ref"]==self.cid for x in snap["auto"]))
        row=next(x for x in snap["review_backlog"] if x["source_ref"]==self.cid)
        self.assertIn("研究次数已用尽",row["next_action"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_holds_and_exhaustion_always_remain_protected(self):
        self.add_official_contact()
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold' WHERE id=?",
            (self.cid,),
        )
        p=self.item()
        self.assertIsNone(AGENT._category_evidence_handoff(self.conn,p))
        self.assertNotEqual(AGENT._review_lane(p),"deep_research")
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='discovered',contact_research_attempts=2 WHERE id=?",
            (self.cid,),
        )
        p=self.item()
        self.assertFalse(AGENT._second_contact_research_cooling(p))
        self.assertEqual(AGENT._category_evidence_handoff(self.conn,p),
                         "category_evidence_wait")
        self.assertEqual(p["contact_research_attempts"],2)

    def test_unverified_buyer_or_country_does_not_get_handoff(self):
        self.add_official_contact()
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='unknown' WHERE id=?",
            (self.cid,),
        )
        self.assertIsNone(AGENT._category_evidence_handoff(self.conn,self.item()))
        self.conn.execute(
            "UPDATE prospect_candidates SET buyer_fit='target_buyer',country_validation_status='likely' WHERE id=?",
            (self.cid,),
        )
        self.assertIsNone(AGENT._category_evidence_handoff(self.conn,self.item()))


if __name__=="__main__":
    unittest.main()
