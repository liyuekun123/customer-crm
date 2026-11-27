"""Synthetic task allocation. No production data or external Provider calls."""
from __future__ import annotations
import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import patch
import db
import lanjing_actionable_dispatcher as D
import lanjing_development_activation_service as ACT
import lanjing_verified_research_outreach_service as OFFICIAL

NOW=dt.datetime(2026,10,28,8,15)


class ActionableDispatchTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(suffix=".sqlite")
        os.close(fd)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        for cid,status,excluded in (
                ("CUS-A","待开发",0),("CUS-B","已发邮件",0),
                ("CUS-C","待开发",1),("CUS-D","暂停",0),
                ("CUS-E","待开发",0)):
            self.conn.execute("""INSERT INTO customers
                (id,name,status,excluded,created_at,updated_at)
                VALUES(?,?,?,?,?,?)""",(cid,"Synthetic "+cid,status,excluded,
                                      "2026-10-20","2026-10-20"))
        self.conn.commit()

    def task(self,tid,cid,kind,state,due,priority="B"):
        self.conn.execute("""INSERT INTO tasks(
            id,customer_id,task_type,processing_state,status,priority,
            due_date,action,created_at,updated_at)
            VALUES(?,?,?,?,'open',?,?,'Synthetic task',
                   '2026-10-20','2026-10-20')""",
            (tid,cid,kind,state,priority,due))
        self.conn.commit()

    def test_excluded_overdue_does_not_occupy_priority_queue(self):
        self.task("T1","CUS-C","lanjing_existing_entity_check",
                  "research_due","2026-10-27 08:00")
        self.task("T2","CUS-D","lanjing_existing_contact_replacement",
                  "research_due","2026-10-27 08:00")
        result=D.plan(self.conn,now=NOW)
        self.assertEqual(result["ready_count"],0)
        self.assertEqual(result["counts"]["blocked"],2)
        self.assertEqual(result["reasons"]["customer_restricted_or_excluded"],2)

    def test_commercial_and_due_followups_outweigh_research(self):
        self.task("T1","CUS-A","lanjing_existing_contact_replacement",
                  "research_due","2026-10-27 07:00","A")
        self.task("T2","CUS-B","no_reply_followup","idle",
                  "2026-10-28 08:00","B")
        self.task("T3","CUS-A","lanjing_pool_research","pool_due",
                  "2026-10-27 07:00","A")
        result=D.plan(self.conn,now=NOW,general_queue={
            "items":[{"id":"T2","queue":"auto_due"}]})
        self.assertEqual([x["task_id"] for x in result["priority_items"]],
                         ["T2","T1","T3"])
        self.assertEqual(result["priority_items"][0]["lane"],"P1")
        self.assertFalse(result["backfill"]["work_authorized"])

    def test_future_and_review_pending_do_not_trigger_early_drafts(self):
        self.task("T1","CUS-B","no_reply_followup","idle",
                  "2026-10-28 10:00")
        self.task("T2","CUS-A","first_touch","awaiting_email_approval",
                  "2026-10-25 09:00")
        self.task("T3","CUS-B","lanjing_existing_country_research",
                  "research_paused_no_new_evidence","2026-10-25 09:00")
        result=D.plan(self.conn,now=NOW)
        self.assertEqual(result["ready_count"],0)
        self.assertEqual(result["counts"]["future"],1)
        self.assertEqual(result["counts"]["needs_human"],1)
        self.assertEqual(result["counts"]["blocked"],1)

    def test_verified_gateway_backfill_is_potential_not_authorization(self):
        self.conn.execute("""INSERT INTO contacts(
          id,customer_id,name,email,verify_result,email_mx,
          verified_at,is_do_not_send)
          VALUES('CON-E','CUS-E','Synthetic contact',
          'buyer@synthetic.example','通过',1,'2026-10-27',0)""")
        self.conn.commit()
        snapshot=D.plan(self.conn,now=NOW,approval_remaining=2)
        self.assertEqual(snapshot["backfill"]["verified_gateway_potential"],1)
        self.assertEqual(snapshot["backfill"]["suggested_lane"],
                         "P4_evidence_supply")
        self.assertEqual(snapshot["backfill"]["fully_preflight_eligible"],0)
        self.assertFalse(snapshot["backfill"]["work_authorized"])
        exhausted=D.plan(self.conn,now=NOW,approval_remaining=0)
        self.assertEqual(exhausted["backfill"]["suggested_lane"],
                         "P4_evidence_supply")
        self.task("T1","CUS-E","first_touch","awaiting_email_approval",
                  "2026-10-28 07:00")
        self.assertEqual(D.plan(self.conn,now=NOW)["backfill"][
                         "verified_gateway_potential"],0)

    def test_history_reply_allows_family_intro_without_grade_evidence(self):
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
           lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT)""")
        self.conn.execute(
            "INSERT INTO lanjing_history_links VALUES('CUS-A','OLD-SYNTHETIC')")
        self.conn.execute("""UPDATE customers SET
           source_primary='shared_knowledge_luoke' WHERE id='CUS-A'""")
        self.conn.commit()
        hist={"evidence":[{"evidence_kind":"customer_reply",
                           "direction":"in","summary":"Interested in product list"}]}
        who=(200,"OLD-CON","buyer@synthetic.example",False,None)
        priority={"buyer_request_evidence_count":0,"signals":[],
                  "evidence_refs":["synthetic reply"],"score":100}
        with patch.object(ACT.FIRST,"_scope"), \
             patch.object(ACT.FIRST,"_facts",return_value=(
                 {"id":"CUS-A","name":"Synthetic warm buyer"},hist)), \
             patch.object(ACT.FIRST,"_restriction_errors",return_value=[]), \
             patch.object(ACT.FIRST,"_products",return_value=([],[])), \
             patch.object(ACT.FIRST,"_has_touch",return_value=False), \
             patch.object(ACT.FIRST,"_has_customer_inbound",return_value=False), \
             patch.object(ACT.FIRST,"_active_draft",return_value=False), \
             patch.object(ACT.FIRST,"_pending_whatsapp",return_value=False), \
             patch.object(ACT.POOL,"_historical_research_allowed",return_value=True), \
             patch.object(ACT.POOL,"_historical_priority",return_value=priority), \
             patch.object(ACT,"contact_choice",return_value=who):
            accounts=ACT.candidates(self.conn)
        self.assertEqual(len(accounts),1)
        self.assertEqual(accounts[0]["product_codes"],[])
        self.assertEqual(accounts[0]["customer"]["id"],"CUS-A")

    def test_funnel_uses_real_worker_preflight_not_raw_contact_count(self):
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT)""")
        self.conn.executemany(
            "INSERT INTO lanjing_history_links VALUES(?,?)",
            [("CUS-A","LEG-A"),("CUS-E","LEG-E")])
        for cid in ("CUS-A","CUS-E"):
            self.conn.execute("""INSERT INTO contacts(
              id,customer_id,email,source,verify_result,email_mx,
              verified_at,is_do_not_send)
              VALUES(?,?,?,'Agent官网研究:https://synthetic.test',
                     '通过',1,'2026-10-27',0)""",
              ("CON-"+cid,cid,cid.lower()+"@synthetic.test"))
        self.conn.commit()
        chosen=dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-A'").fetchone())
        with patch.object(OFFICIAL,"_rows",return_value=[
            ({"id":"CON-CUS-A","email":"cus-a@synthetic.test"},chosen)]), \
             patch.object(OFFICIAL,"_source_valid",return_value=True), \
             patch.object(OFFICIAL.FIRST,"_facts",return_value=(
                 {"domain":"synthetic.test"},{})), \
             patch("lanjing_historical_referral_intelligence.provider_history_pack",
                   return_value={"history":"synthetic"}), \
             patch("lanjing_retained_ai_fit_service.positive_review",
                   return_value=False):
            result=D.plan(self.conn,now=NOW,approval_remaining=2)
        self.assertEqual(result["backfill"]["verified_gateway_potential"],2)
        self.assertEqual(result["backfill"]["fully_preflight_eligible"],1)
        self.assertEqual(result["backfill"]["needs_first_party_buyer_fit_review"],1)
        self.assertEqual(result["backfill"]["draftable_after_rejection_cache"],1)
        self.assertEqual(result["backfill"]["preflight_reasons"],{
            "eligible_for_worker_preflight":1,"no_buyer_fit_review":1})
        self.assertEqual(result["backfill"]["suggested_lane"],
                         "P3_verified_gateway_preflight")
        self.assertFalse(result["backfill"]["work_authorized"])


if __name__=="__main__":
    unittest.main()
