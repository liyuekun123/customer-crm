"""Synthetic-only first-touch handoff and race/terminal-state checks."""
import unittest
from unittest.mock import patch
import db
import prospect_first_touch_v3 as FT
import prospect_promotion_service as PPS
import prospect_inventory_v3 as INV
import agent_work_service as AWS
import test_daily_acquisition_controller as FIX

class FirstTouchV3Tests(unittest.TestCase):
    setUp=FIX.DailyAcquisitionControllerTests.setUp
    tearDown=FIX.DailyAcquisitionControllerTests.tearDown
    _seed_promotable_candidate=FIX.DailyAcquisitionControllerTests._seed_promotable_candidate
    def promoted(self):
        self._seed_promotable_candidate()
        r=PPS.promote_candidate(self.conn,"PRO-P",actor="daily_acquisition")
        self.conn.commit()
        return r
    def test_legacy_first_party_recovery_not_sales_or_cross_domain(self):
        p={"id":"PRO-SYN","domain":"synthetic.example"}
        c={"email":"purchase@synthetic.example","source":"Agent官网研究:https://synthetic.example/contact",
           "notes":"Official contact page excerpt: purchase@synthetic.example","role_class":"采购","is_do_not_send":0,"email_mx":None}
        self.assertTrue(FT.official_research_route(p,c))
        self.assertFalse(FT.official_research_route(p,{**c,"source":"External Agent API:synthetic"}))
        self.assertFalse(FT.official_research_route(p,{**c,"source":"Agent官网研究:https://other.example/contact"}))
        self.assertFalse(FT.official_research_route(p,{**c,"email":"sales@synthetic.example","notes":"sales@synthetic.example","role_class":"销售"}))
        self.assertFalse(FT.official_research_route(p,{**c,"is_do_not_send":1}))
        self.assertFalse(FT.official_research_route(p,{**c,"notes":"missing original address"}))

    def test_atomic_next_task_and_idempotency(self):
        r=self.promoted()
        self.assertEqual(r["next_action"],"first_touch")
        c,t=r["customer_id"],r["task_id"]
        self.assertEqual([x["id"] for x in FT.tasks(self.conn,c)],[t])
        self.assertEqual(INV.first_touch_candidates(self.conn)["tasks"],[t])
        self.assertEqual(PPS.promote_candidate(self.conn,"PRO-P",actor="daily_acquisition")["customer_id"],c)
        self.conn.commit()
        self.assertEqual(len(FT.tasks(self.conn,c)),1)
        self.assertEqual(FT.outboxes(self.conn,c),[])
        self.assertEqual(FT.tasks(self.conn,c)[0]["requires_approval"],1)
    def test_claim_single_flight_stale_and_uncertain(self):
        r=self.promoted();c,t=r["customer_id"],r["task_id"]
        self.assertTrue(FT.claim(self.conn,c,t)["eligible"])
        other=db.get_conn(self.path)
        try:
            self.assertFalse(FT.claim(other,c,t)["eligible"])
        finally:other.close()
        self.conn.execute("UPDATE tasks SET updated_at='2000-01-01 00:00:00' WHERE id=?",(t,))
        self.assertEqual(FT.retire_stale(self.conn),1)
        self.conn.commit()
        self.assertEqual(FT.state(self.conn,c)["state"],"needs_human")
        self.assertFalse(FT.claim(self.conn,c,t)["eligible"])
        self.assertEqual(FT.outboxes(self.conn,c),[])
    def test_reply_after_claim_cancels_undrafted_action(self):
        r=self.promoted();c,t=r["customer_id"],r["task_id"]
        customer=dict(self.conn.execute("SELECT * FROM customers WHERE id=?",(c,)).fetchone())
        contact=FT.routes(self.conn,c)[0]
        self.assertTrue(FT.claim(self.conn,c,t)["eligible"])
        self.conn.execute("""INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj)
          VALUES('EVT-V308',?,'email','in','客户回复',?)""",(c,db.now_str()))
        self.assertEqual(FT.recheck_claim(self.conn,customer,contact,t),"reply_received")
        self.assertEqual(FT.retire_stale(self.conn),1)
        self.conn.commit()
        self.assertEqual(FT.tasks(self.conn,c)[0]["status"],"closed")
        self.assertEqual(FT.state(self.conn,c)["state"],"reply_received")
        self.assertEqual(FT.outboxes(self.conn,c),[])
    def test_owner_and_address_changed_after_model(self):
        r=self.promoted();c,t=r["customer_id"],r["task_id"]
        customer=dict(self.conn.execute("SELECT * FROM customers WHERE id=?",(c,)).fetchone())
        contact=FT.routes(self.conn,c)[0]
        self.assertTrue(FT.claim(self.conn,c,t)["eligible"])
        self.conn.execute("UPDATE contacts SET email='changed@synthetic.example' WHERE id=?",(contact["id"],))
        self.assertEqual(FT.recheck_claim(self.conn,customer,contact,t),"recipient_changed_or_suppressed")
        self.conn.execute("UPDATE customers SET owner_user_id=NULL WHERE id=?",(c,))
        self.assertEqual(FT.recheck_claim(self.conn,customer,contact,t),"owner_or_customer_changed")
    def test_canary_research_only_never_enters_generic_lane(self):
        with patch.object(FT,"v2_review_required",return_value=True):
            r=self.promoted()
            self.assertEqual(r["next_action"],"research")
            self.assertEqual(FT.state(self.conn,r["customer_id"])["state"],"research_or_human_review_required")
            self.assertEqual(INV.first_touch_candidates(self.conn)["tasks"],[])
            self.assertEqual(INV.first_touch_candidates(self.conn)["candidates"],[])
    def test_no_valid_route_preserves_internal_research(self):
        with patch.object(FT,"routes",return_value=[]):
            r=self.promoted()
            self.assertEqual(r["next_action"],"research")
            self.assertEqual(FT.tasks(self.conn,r["customer_id"]),[])
            self.assertEqual(FT.outboxes(self.conn,r["customer_id"]),[])
    def test_cancelled_outbox_never_replays_cold_first_touch(self):
        r=self.promoted();c,t=r["customer_id"],r["task_id"]
        self.conn.execute("INSERT INTO email_outbox(id,customer_id,task_id,status) VALUES('EML-SYN-V308',?,?,'cancelled')",(c,t))
        self.conn.commit()
        self.assertEqual(FT.state(self.conn,c)["state"],"outbox_terminal_review")
        self.assertFalse(FT.claim(self.conn,c,t)["eligible"])
if __name__=="__main__":unittest.main()
