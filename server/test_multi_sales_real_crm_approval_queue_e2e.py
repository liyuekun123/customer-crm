"""Real M663 approval fixture -> M664 queue -> due consumer, no mock of verifier."""
import os,sqlite3,unittest
from pathlib import Path
from unittest.mock import patch
from test_multi_sales_m663_handoff_receipts import GenericPersonalHandoffTests
import multi_sales_crm_approval_queue_bridge as BRIDGE

class ActualApprovalQueueIntegration(GenericPersonalHandoffTests):
    def setUp(self):
        super().setUp()
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.sent=[]
        # Reuse the exact production-shaped synthetic CRM fixture and M663
        # verifier; only SMTP transport remains fake.
        for i in range(3):
            spec=self.fx.spec(i)
            with sqlite3.connect(spec.queue_path) as c:
                c.execute("""CREATE TABLE IF NOT EXISTS m664_offline_handoffs
                 (slot TEXT,email_id TEXT PRIMARY KEY,account_id TEXT,
                  owner_user_id TEXT,sender TEXT,approved_hash TEXT,
                  send_at_beijing TEXT,state TEXT,revision INTEGER)""")
    def enqueue(self,i):
        return BRIDGE.enqueue_from_crm(self.db,self.fx.spec(i),
            email_id=self.eid(i),approved_hash=self.hashes[self.eid(i)],
            send_at_beijing=self.when)
    def dispatch(self,i):
        return BRIDGE.dispatch_account_due(self.db,self.fx.spec(i),
            now_due_check=lambda _:True,
            transport=lambda *a:self.sent.append(a) or {"fake":"accepted"})
    def test_real_m663_three_accounts_end_to_end(self):
        for i in range(3):
            self.assertTrue(self.enqueue(i)["new"])
        for i in range(3):
            r=self.dispatch(i)
            self.assertEqual(len(r),1,r)
            self.assertTrue(r[0]["submitted"],r)
        self.assertEqual(len(self.sent),3)
        self.assertEqual(len({x[0] for x in self.sent}),3)
    def test_real_m663_revoked_approval_blocks_queue(self):
        eid=self.eid(0)
        self.conn.execute("UPDATE email_outbox SET approval_status='revoked' WHERE id=?",(eid,))
        self.conn.commit()
        with self.assertRaises(BRIDGE.SCHED.WorkflowError):self.enqueue(0)
    def test_real_m663_revoked_after_queue_blocks_dispatch(self):
        self.enqueue(0)
        self.conn.execute("UPDATE email_outbox SET approval_status='revoked' WHERE id=?",(self.eid(0),))
        self.conn.commit()
        self.assertEqual(self.dispatch(0)[0]["state"],"blocked")
        self.assertFalse(self.sent)
    def test_real_m663_body_mutation_blocks_queue(self):
        self.conn.execute("UPDATE email_outbox SET body_text='tampered' WHERE id=?",(self.eid(1),))
        self.conn.commit()
        with self.assertRaises(BRIDGE.SCHED.WorkflowError):self.enqueue(1)
    def test_real_m663_foreign_account_denied(self):
        spec=self.fx.spec(0)
        self.assertFalse(BRIDGE.current_approval(self.db,spec)(
            self.fx.spec(1).account_id,spec.owner_user_id,self.eid(0),
            self.hashes[self.eid(0)],self.when))
    def test_real_m663_missing_handoff_intent_denied(self):
        self.conn.execute("DELETE FROM personal_email_handoff_intents WHERE email_id=?",(self.eid(2),))
        self.conn.commit()
        with self.assertRaises(BRIDGE.SCHED.WorkflowError):self.enqueue(2)
    def test_real_m663_replay_does_not_send_twice(self):
        self.enqueue(0);self.dispatch(0)
        self.assertEqual(self.dispatch(0),[])
        self.assertEqual(len(self.sent),1)
if __name__=="__main__":unittest.main()
