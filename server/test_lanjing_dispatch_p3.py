"""Phase 3 maturity and capacity regressions. No real Provider or customer."""
import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import lanjing_actionable_dispatcher as DISPATCH
import lanjing_development_activation_service as ACT
import lanjing_dispatch_yield as YIELD
import provider_efficiency_guard as EFFICIENCY


class DynamicDispatchTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="p3-synthetic-",suffix=".db")
        os.close(fd)
        self.addCleanup(lambda:os.path.exists(self.path) and os.unlink(self.path))
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT)""")
        self.conn.execute("""INSERT INTO customers
            (id,name,status,excluded,created_at,updated_at)
            VALUES('CUS-SYN','Synthetic Polymer Firm','待开发',0,
                   '2026-10-20','2026-10-20')""")
        self.conn.execute(
            "INSERT INTO lanjing_history_links VALUES('CUS-SYN','OLD-SYN')")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,task_type,
            processing_state,status,priority,kind,is_send,requires_approval,
            due_date,action,created_at,updated_at)
            VALUES('TSK-SYN','CUS-SYN','lanjing_development_activate',
            'contact_preflight','open','A','action',0,1,
            '2026-10-25 08:00:00','Verify actual contact',
            '2026-10-25','2026-10-25')""")
        self.conn.commit()

    def test_missing_contact_migrates_once_to_replacement_not_loop(self):
        with patch.object(ACT.FIRST,"_scope"), \
             patch.object(ACT.FIRST,"_facts",return_value=(
                 {"id":"CUS-SYN","domain":"synthetic.invalid"},
                 {"company":{"legacy_customer_id":"OLD-SYN"}})), \
             patch.object(ACT.POOL,"_historical_research_allowed",
                          return_value=True), \
             patch.object(ACT,"contact_choice",return_value=None), \
             patch.object(ACT.REFERRAL,"explicit_referral",
                          return_value={"known":False}), \
             patch.object(ACT.FIRST,"_products",return_value=([],[])), \
             patch.object(ACT,"_make_approval_draft") as provider:
            a=ACT.promote_prepared(self.conn,limit=2)
            b=ACT.promote_prepared(self.conn,limit=2)
        self.assertEqual(a["items"][0]["blocked"],"verified_contact_missing")
        self.assertEqual(b["items"],[])
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-SYN'"
        ).fetchone()[0],"needs_contact_replacement")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        provider.assert_not_called()

    def test_known_verified_contact_without_grade_still_reaches_copy_worker(self):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,verify_result,email_mx,verified_at,
            is_do_not_send)
            VALUES('CON-SYN','CUS-SYN','buyer@synthetic.invalid',
                   '通过',1,'2026-10-20',0)""")
        self.conn.commit()
        result={"created":False,"blocked":"synthetic_no_provider_execution"}
        with patch.object(ACT.FIRST,"_scope"), \
             patch.object(ACT.FIRST,"_facts",return_value=(
                 {"id":"CUS-SYN","domain":"synthetic.invalid"},
                 {"company":{"legacy_customer_id":"OLD-SYN"}})), \
             patch.object(ACT.POOL,"_historical_research_allowed",
                          return_value=True), \
             patch.object(ACT,"contact_choice",return_value=(
                 90,"OLD-CON","buyer@synthetic.invalid",False,"CON-SYN")), \
             patch.object(ACT.REFERRAL,"explicit_referral",
                          return_value={"known":False}), \
             patch.object(ACT.FIRST,"_products",return_value=([],[])), \
             patch.object(ACT,"_verify_staged",return_value={"ready":True}), \
             patch.object(ACT.POOL,"_historical_priority",
                          return_value={"evidence_refs":["historic source"]}), \
             patch.object(ACT,"_make_approval_draft",
                          return_value=result) as copy:
            outcome=ACT.promote_prepared(self.conn,limit=1)
        self.assertEqual(outcome["items"][0]["blocked"],
                         "synthetic_no_provider_execution")
        self.assertEqual(copy.call_count,1)
        self.assertEqual(copy.call_args.args[2]["product_codes"],[])

    def test_identical_rejected_copy_is_deferred_not_rechecked_every_tick(self):
        self.conn.execute("""INSERT INTO contacts(
            id,customer_id,email,verify_result,email_mx,verified_at,
            is_do_not_send)
            VALUES('CON-SYN','CUS-SYN','buyer@synthetic.invalid',
                   '通过',1,'2026-10-20',0)""")
        self.conn.commit()
        with patch.object(ACT.FIRST,"_scope"), \
             patch.object(ACT.FIRST,"_facts",return_value=(
                 {"id":"CUS-SYN","domain":"synthetic.invalid"},
                 {"company":{"legacy_customer_id":"OLD-SYN"}})), \
             patch.object(ACT.POOL,"_historical_research_allowed",
                          return_value=True), \
             patch.object(ACT,"contact_choice",return_value=(
                 90,"OLD-CON","buyer@synthetic.invalid",False,"CON-SYN")), \
             patch.object(ACT.REFERRAL,"explicit_referral",
                          return_value={"known":False}), \
             patch.object(ACT.FIRST,"_products",return_value=([],[])), \
             patch.object(ACT,"_verify_staged",return_value={"ready":True}), \
             patch.object(ACT.POOL,"_historical_priority",
                          return_value={"evidence_refs":["synthetic"]}), \
             patch.object(ACT,"_make_approval_draft",return_value={
                 "created":False,"blocked":"provider_copy_rejected_cached"
             }) as worker:
            first=ACT.promote_prepared(self.conn,limit=2)
            second=ACT.promote_prepared(self.conn,limit=2)
        self.assertEqual(worker.call_count,1)
        self.assertFalse(first["items"][0]["provider_called"])
        self.assertTrue(first["items"][0]["deferred_until"])
        self.assertEqual(second["items"],[])
        stored=self.conn.execute(
            "SELECT requires_approval,due_date,next_worker_at FROM tasks"
            " WHERE id='TSK-SYN'").fetchone()
        self.assertEqual(stored["requires_approval"],0)
        self.assertEqual(stored["due_date"],stored["next_worker_at"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_cached_provider_outcome_blocks_same_evidence_fingerprint(self):
        EFFICIENCY.mark(self.conn,"CUS-SYN","stable-source",
            "provider_copy_rejected_cached",task_name="copy:synthetic")
        self.assertFalse(EFFICIENCY.can_attempt(
            self.conn,"CUS-SYN","stable-source",task_name="copy:synthetic"))
        self.assertTrue(EFFICIENCY.can_attempt(
            self.conn,"CUS-SYN","genuinely-new-source",task_name="copy:synthetic"))

    def test_dynamic_capacity_reassigns_after_p2_exhausts(self):
        before={"backfill":{"fully_preflight_eligible":3,
                             "needs_first_party_buyer_fit_review":2,
                             "approval_capacity_available":True},
                "priority_items":[{"lane":"P2"}]}
        after={**before,"priority_items":[]}
        self.assertEqual(DISPATCH.allocate(before)["fit_limit"],2)
        self.assertEqual(DISPATCH.allocate(
            before,stage="after_workers")["official_draft_limit"],2)
        self.assertEqual(DISPATCH.allocate(
            after,stage="after_workers")["official_draft_limit"],3)
        no_slots={**after,"backfill":{
            **after["backfill"],"approval_capacity_available":False}}
        self.assertEqual(DISPATCH.allocate(
            no_slots,stage="after_workers")["official_draft_limit"],0)
        self.assertEqual(DISPATCH.allocate(
            after,stage="after_workers")["send_authorized"],False)

    def test_feedback_distinguishes_activity_from_draft_yield(self):
        r=YIELD.cycle_feedback(
            fit={"provider_calls":0,"no_progress_reasons":{
                "unchanged_fit_or_evidence":6}},
            promoted={"items":[{"blocked":"verified_contact_missing"}]},
            cold={"drafts":{"ai_provider_attempted":0,
                            "identical_rejections_skipped":1,"created":0}})
        self.assertEqual(r["warm_drafts_created"],0)
        self.assertEqual(r["identical_rejects_skipped"],1)
        self.assertEqual(r["no_progress_reasons"]["buyer_fit:unchanged_fit_or_evidence"],6)
        self.assertFalse(r["sent"])

    def test_daily_yield_does_not_count_worker_heartbeats_as_mail(self):
        s=YIELD.snapshot(self.conn,now=dt.datetime(2026,10,28,10,0))
        self.assertEqual(s["real_first_touch_outboxes_created_today"],0)
        self.assertEqual(s["first_touch_currently_awaiting_approval"],0)
        self.assertEqual(s["ai_relevance_or_first_touch_calls_today"],0)


if __name__=="__main__":
    unittest.main()
