import sqlite3,unittest
from unittest.mock import patch
import db
import reply_next_action_policy as P
import inbound_reply_task_service as IRT
import email_ai_service as AIS

class ReplyNextActionTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:");self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close);db.init_db(self.c)
        self.c.execute("INSERT INTO customers(id,name,status,owner_user_id,country,tz) VALUES('CUS-X','Synthetic Polymers','已回复','usr_alex','印度','Asia/Kolkata')")
        self.c.execute("INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,body) VALUES('EVT-X','CUS-X','email','in','客户回复','2026-11-26 15:00:00','We will confirm after review.')")
        self.c.execute("INSERT INTO tasks(id,customer_id,event_id,source_event_id,task_type,status,note,processing_state) VALUES('TSK-X','CUS-X','EVT-X','EVT-X','reply_review','open',?,'idle')",(IRT.REPLY_REVIEW_MARKER,))
        self.i={"id":"INB-X","customer_id":"CUS-X","event_id":"EVT-X"}
        self.raw={"reply_decision":"review_later","reply_decision_reason":"客户需要评估","review_after_days":10,"recontact_plan":"复核真实报价；如有更有价值条件则准备待审核稿","suggested_reply_body":"","questions":[],"requested_actions":[]}
    def test_semantic_choice_not_keyword_gate(self):
        self.assertEqual(P.decision(self.raw)["action"],"review_later")
        for changes in ({"questions":["Please quote 770"]},{"requested_actions":["quote"]},{"suggested_reply_body":"Dear Buyer, ..."},{"blocking_questions":[{"question":"Price?"}]},{"review_after_days":-1}):
            self.assertIsNone(P.decision({**self.raw,**changes}))
        self.assertIsNone(P.decision({"suggested_reply_body":""}))
    def test_plan_closes_exact_review_and_reconcile_does_not_reopen(self):
        r=P.apply(self.c,self.i,P.decision(self.raw),due="2026-12-07 12:30:00")
        self.assertTrue(r["applied"])
        self.assertEqual(self.c.execute("SELECT status FROM tasks WHERE id='TSK-X'").fetchone()[0],"done")
        t=dict(self.c.execute("SELECT * FROM tasks WHERE id=?",(r["next_task_id"],)).fetchone())
        self.assertEqual((t["is_send"],t["worker_state"],t["source_event_id"]),(0,"manual_only","EVT-X"))
        self.assertIn("新报价",t["note"])
        self.assertTrue(IRT._honor_explicit_no_reply_decision(self.c,"CUS-X","EVT-X",actor="system")["handledByNoReplyDecision"])
        self.assertFalse(P.apply(self.c,self.i,P.decision(self.raw))["applied"])
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_new_reply_supersedes_old_plan_only(self):
        r=P.apply(self.c,self.i,P.decision(self.raw),due="2026-12-07 12:30:00")
        self.c.execute("INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj,body) VALUES('EVT-Y','CUS-X','email','in','客户回复','2026-11-27 15:00:00','Please send samples.')")
        self.assertEqual(P.supersede_review_on_new_reply(self.c,"CUS-X","EVT-Y"),[r["next_task_id"]])
        self.assertEqual(P.supersede_review_on_new_reply(self.c,"CUS-X","EVT-Y"),[])
    def test_approved_or_active_reply_not_overwritten(self):
        self.c.execute("INSERT INTO email_outbox(id,customer_id,reply_to_inbound_id,status,approval_status) VALUES('EML-X','CUS-X','INB-X','awaiting_approval','awaiting_approval')")
        self.assertEqual(P.apply(self.c,self.i,P.decision(self.raw))["reason"],"active_reply_draft")
    def test_close_round_does_not_pause_customer(self):
        r=P.apply(self.c,self.i,P.decision({**self.raw,"reply_decision":"close_round","review_after_days":0,"recontact_plan":""}))
        self.assertTrue(r["applied"]);self.assertIsNone(r["next_task_id"])
        self.assertEqual(self.c.execute("SELECT status FROM customers WHERE id='CUS-X'").fetchone()[0],"已回复")
    def test_due_local_workday(self):
        with patch.object(P.SV,"next_workday",side_effect=lambda d,c:d):
            self.assertEqual(P.due_date({"tz":"Asia/Kolkata"},10,"2026-11-27 14:00:00"),"2026-12-07 12:30:00")
