"""Synthetic first-touch dependency and same-task alternative regression."""
import unittest
from unittest.mock import patch
import db
import prospect_first_touch_qev as D
import quickemailverification_service as Q
import lanjing_qev_contact_recovery as R
from test_qev_contact_recovery_v1 import ContactRecoveryV1Tests as FIX

class FirstTouchQEVTests(unittest.TestCase):
    setUp=FIX.setUp
    customer=FIX.customer
    contact=FIX.contact
    qev=FIX.qev
    _backfill=FIX._backfill
    _job=FIX._job
    _test_sender=FIX._test_sender
    _fake_author=FIX._fake_author
    _fake_create_draft=FIX._fake_create_draft
    def task(self,reason='qev_verification_pending',legacy=False):
        self.customer(); self.contact('CON-BAD','bad@example.test')
        now=db.now_str()
        note='agent_source=prospect:PRO-SYN:initial\nagent_channel=email'
        if legacy:note+='\nv3_first_touch_result=pre_provider_admission'
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,kind,priority,status,task_type,processing_state,is_send,requires_approval,note,created_at,updated_at)
            VALUES('TSK-ORIGINAL','CUS-SYN','synthetic','action','A','open','first_touch',?,?,1,?,?,?)""",('needs_human' if legacy else 'prospect_draft_running',0 if legacy else 1,note,now,now))
        if legacy:
            self.conn.execute("""INSERT INTO tasks(id,customer_id,action,kind,status,task_type,processing_state,is_send,note,created_at,updated_at)
                VALUES('TSK-OLD-GATE','CUS-SYN','synthetic','waiting','open','human_review','idle',0,?,?,?)""",('agent_source=prospect:PRO-SYN:initial-blocked\n原因：'+reason+'\n',now,now))
        else:
            self.assertTrue(D.park(self.conn,'TSK-ORIGINAL',dict(self.conn.execute('SELECT * FROM customers').fetchone()),dict(self.conn.execute('SELECT * FROM contacts').fetchone()),reason))
        self.conn.commit()
    def original(self):return dict(self.conn.execute("SELECT * FROM tasks WHERE id='TSK-ORIGINAL'").fetchone())
    def test_wait_and_resume_exact_address_once(self):
        self.task(); self.qev('bad@example.test',status='queued',verdict=None)
        with patch.object(Q,'gate',side_effect=AssertionError('must not requeue already reserved address')):
            D.reconcile(self.conn); self.assertEqual(self.original()['is_send'],0)
            self.conn.execute("UPDATE crm_qev_verifications SET status='passed',verdict='valid',safe_to_send=1 WHERE email='bad@example.test'")
            self.assertEqual(D.reconcile(self.conn),{'resumed':1});self.assertEqual(D.reconcile(self.conn),{})
        self.assertEqual((self.original()['is_send'],self.original()['requires_approval'],self.original()['processing_state']),(1,1,'idle'))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)
    def test_legacy_timeout_not_recharged(self):
        self.task(legacy=True); self.qev('bad@example.test',status='retry',verdict=None)
        self.conn.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('bad@example.test',?,'retry')",(db.now_str(),))
        with patch.object(Q,'gate',side_effect=AssertionError('no second paid attempt or queue')):
            self.assertEqual(D.reconcile(self.conn),{'review':1});self.assertEqual(D.reconcile(self.conn),{})
        self.assertEqual(D.active(self.original())['state'],'review')
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id='TSK-OLD-GATE'").fetchone()[0],'closed')
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM crm_qev_api_audit').fetchone()[0],1)
    def test_legacy_explicit_timeout_waits_and_original_resumes(self):
        self.task(legacy=True);self.qev('bad@example.test',status='retry',verdict=None)
        self.conn.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result,reason) VALUES('bad@example.test',?,'retry','api_timeout')",(db.now_str(),))
        D.reconcile(self.conn) # legacy adoption can already persist waiting in the same pass
        self.assertEqual(D.active(self.original())['state'],'waiting')
        self.assertEqual(self.original()['processing_state'],'deferred')
        self.conn.execute("UPDATE crm_qev_verifications SET status='passed',verdict='valid',safe_to_send=1 WHERE email='bad@example.test'")
        self.assertEqual(D.reconcile(self.conn),{'resumed':1})
        self.assertEqual(self.original()['is_send'],1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)

    def test_previous_terminal_review_with_real_timeout_returns_to_wait(self):
        self.task();self.qev('bad@example.test',status='retry',verdict=None)
        self.conn.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('bad@example.test',?,'retry')",(db.now_str(),))
        D.reconcile(self.conn)
        self.assertEqual(D.active(self.original())['state'],'review')
        # Synthetic legacy fixture: restore the recorded actual timeout reason.
        self.conn.execute("UPDATE crm_qev_api_audit SET reason='api_timeout'")
        self.assertEqual(D.reconcile(self.conn),{'waiting':1})
        self.assertEqual(D.active(self.original())['state'],'waiting')
        self.assertEqual(D.reconcile(self.conn),{})
        self.assertEqual(self.original()['is_send'],0)

    def test_invalid_reuses_original_for_verified_alternative(self):
        self.task('qev_blocked'); self.contact('CON-GOOD','buyer@example.test'); self.qev('bad@example.test');self.qev('buyer@example.test',status='passed',verdict='valid',safe=True)
        self.assertEqual(D.reconcile(self.conn),{'alternative':1});self._backfill()
        state=R.advance_one(self.conn,self._job());self.conn.commit()
        self.assertEqual(state['state'],'ready_for_draft')
        with patch('multi_sales_email_policy.ai_sender_context',return_value=self._test_sender()),patch('email_ai_provider.provider_status',return_value={'mode':'codex','effective_model':'synthetic'}):
            result=R.write_ready_one(self.conn,state,author=self._fake_author,create_fn=self._fake_create_draft)
        self.assertTrue(result['created'],result)
        self.assertEqual(self.conn.execute("SELECT task_id,status FROM email_outbox").fetchone()[:],('TSK-ORIGINAL','awaiting_approval'))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks WHERE task_type='first_touch'").fetchone()[0],1)
        self.assertEqual(self.original()['processing_state'],'awaiting_email_approval')
    def test_changed_owner_and_manual_pause_never_resume(self):
        self.task();self.qev('bad@example.test',status='passed',verdict='valid',safe=True)
        self.conn.execute("UPDATE customers SET owner_user_id=NULL WHERE id='CUS-SYN'")
        self.assertEqual(D.reconcile(self.conn),{});self.assertEqual(self.original()['is_send'],0)
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex',excluded=1 WHERE id='CUS-SYN'")
        self.assertEqual(D.reconcile(self.conn),{});self.assertEqual(self.original()['is_send'],0)
    def test_changed_exact_address_is_not_reused(self):
        self.task();self.qev('bad@example.test',status='passed',verdict='valid',safe=True)
        self.conn.execute("UPDATE contacts SET email='different@example.test' WHERE id='CON-BAD'")
        self.assertEqual(D.reconcile(self.conn),{'review':1});self.assertEqual(self.original()['is_send'],0)
    def test_later_operator_note_or_closed_task_never_revives(self):
        self.task();self.qev('bad@example.test',status='passed',verdict='valid',safe=True)
        self.conn.execute("UPDATE tasks SET note=note||char(10)||'manual hold' WHERE id='TSK-ORIGINAL'")
        self.assertEqual(D.reconcile(self.conn),{});self.assertEqual(self.original()['is_send'],0)
    def test_terminal_new_evidence_queues_procurement_once_without_reset(self):
        import lanjing_procurement_contact_research_service as P
        self.task();self.qev('bad@example.test',status='retry',verdict=None)
        self.conn.execute("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('bad@example.test',?,'retry')",(db.now_str(),))
        P.ensure_schema(self.conn)
        now=db.now_str()
        self.conn.execute("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,created_at,updated_at) VALUES('CUS-SYN',?,'done',8,'2099-01-01 00:00:00',?,?)",(P.VERSION,now,now))
        self.assertEqual(D.reconcile(self.conn),{'review':1})
        row=self.conn.execute("SELECT status,attempt_count,next_due_at FROM crm_procurement_research WHERE customer_id='CUS-SYN'").fetchone()
        self.assertEqual(row[:2],('deferred',8))
        self.conn.execute("UPDATE crm_procurement_research SET status='retry',next_due_at='2099-01-01 00:00:00' WHERE customer_id='CUS-SYN'")
        self.assertEqual(D.reconcile(self.conn),{})
        self.assertEqual(self.conn.execute("SELECT status,attempt_count,next_due_at FROM crm_procurement_research WHERE customer_id='CUS-SYN'").fetchone()[:],('retry',8,'2099-01-01 00:00:00'))
