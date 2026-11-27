import os
import tempfile
import unittest

import db
from db import IdGen
from importers import common as C
import opportunity_sample_service as OSSAMPLE
import opportunity_service as OPS
import opportunity_signal_service as OSS


class OpportunitySampleServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix='opp-sample-', suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,profile_md,created_at,updated_at)
               VALUES('CUS-SMP','Sample Co','跟进中','India','verified profile',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(
                 id,customer_id,name,role,email,is_primary,is_do_not_send,verify_result,role_class
               ) VALUES(
                 'CON-SMP','CUS-SMP','Buyer','Procurement','buyer@example.com',1,0,'通过','采购'
               )"""
        )
        self.conn.execute(
            "INSERT INTO products(code,name,category,source) VALUES('AO-1010','Antioxidant 1010','ANTIOXIDANTS','test')"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _opp(self, stage='qualified'):
        return OPS.create_opportunity(
            self.conn, 'CUS-SMP', title='Sample project', stage=stage,
            product_codes=['AO-1010'], application='PP', actor='test',
        )

    def _commercial_task(self, opp_id):
        now = db.now_str()
        tid = C.add_structured_task(
            self.conn, IdGen(self.conn, 'tasks', 'TSK'), 'CUS-SMP',
            opportunity_id=opp_id, action='样品商业执行', due_date=now,
            kind='action', priority='A',
            note=(
                '【V3 Opportunity Task v1】\n'
                f'opportunity_id={opp_id}\nproducts=AO-1010\n'
                'commercial_work=sample\n'
                'commercial_questions=sample_quantity,sample_shipping_details'
            ),
            is_send=0, task_type='opportunity_prepare_quote_sample',
            trigger_type='opportunity_next_action', trigger_at=now,
            requires_approval=False,
            policy={'channel':'email','requires_approval':False},
        )
        self.conn.commit()
        return tid

    def test_real_sample_reply_send_creates_tracking_but_never_marks_shipped(self):
        opp = self._opp('qualified')
        task_id = self._commercial_task(opp['id'])
        signal = OSS.on_outbound_sent(
            self.conn,
            task_id=task_id, customer_id='CUS-SMP', event_id=None,
            sent_at='2026-10-04 10:00:00', channel='email',
            source_ref_id='EML-SAMPLE-1', actor='test',
        )
        self.conn.commit()
        self.assertTrue(signal['applied'])
        self.assertEqual(signal['stage_after'], 'quote_sample')
        tracking = signal['sample_tracking']
        self.assertEqual(tracking['status'], 'awaiting_details')
        self.assertFalse(tracking['marks_shipped'])
        rows = OSSAMPLE.list_for_opportunity(self.conn, opp['id'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['product_code'], 'AO-1010')
        self.assertEqual(rows[0]['status'], 'awaiting_details')
        self.assertIsNone(rows[0]['tracking_no'])
        self.assertIsNone(rows[0]['shipped_at'])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE opportunity_id=? AND status='open' AND task_type='opportunity_wait_reply'",
            (opp['id'],),
        ).fetchone()[0], 1)

        repeated = OSS.on_outbound_sent(
            self.conn,
            task_id=task_id, customer_id='CUS-SMP', event_id=None,
            sent_at='2026-10-04 10:00:00', channel='email',
            source_ref_id='EML-SAMPLE-1', actor='test',
        )
        self.assertFalse(repeated['applied'])
        self.assertTrue(repeated['reused'])
        self.assertEqual(len(OSSAMPLE.list_for_opportunity(self.conn, opp['id'])), 1)

    def test_shipping_and_delivery_require_real_evidence_then_advance_trial_and_schedule_feedback(self):
        opp = self._opp('quote_sample')
        task_id = self._commercial_task(opp['id'])
        tracking = OSSAMPLE.ensure_from_request(
            self.conn, opportunity_id=opp['id'], source_task_id=task_id,
            source_event_id=None, product_codes=['AO-1010'],
            details_missing=False, actor='test',
        )
        sample_id = tracking['created'][0]
        now = db.now_str()
        wait_id = C.add_structured_task(
            self.conn, IdGen(self.conn, 'tasks', 'TSK'), 'CUS-SMP',
            opportunity_id=opp['id'], action='等待客户回复', due_date=now,
            kind='waiting', priority='B', note='sample wait', is_send=0,
            task_type='opportunity_wait_reply', trigger_type='opportunity_sent_wait',
            trigger_at=now, requires_approval=False,
            policy={'channel':'email','requires_approval':False},
            source_task_id=task_id,
        )
        self.conn.execute(
            "UPDATE tasks SET status='done',processing_state='done',done_at=?,updated_at=? WHERE id=?",
            (now, now, task_id),
        )
        self.conn.commit()

        with self.assertRaises(ValueError):
            OSSAMPLE.record_delivery(
                self.conn, sample_id, delivered_at='2026-10-06 09:00:00', actor='test'
            )
        with self.assertRaises(ValueError):
            OSSAMPLE.record_shipment(
                self.conn, sample_id, courier=None, tracking_no=None,
                shipped_at='2026-10-05 09:00:00', actor='test'
            )

        shipped = OSSAMPLE.record_shipment(
            self.conn, sample_id, courier='DHL', tracking_no='TRACK-001',
            shipped_at='2026-10-05 09:00:00',
            shipping_details='Customer confirmed courier address',
            requested_qty='500 g', actor='test',
        )
        self.assertEqual(shipped['status'], 'shipped')
        self.assertEqual(shipped['tracking_no'], 'TRACK-001')
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'quote_sample')

        delivered = OSSAMPLE.record_delivery(
            self.conn, sample_id, delivered_at='2026-10-06 09:30:00',
            feedback_after_days=7, actor='test',
        )
        self.conn.commit()
        self.assertTrue(delivered['all_active_samples_delivered'])
        self.assertTrue(delivered['opportunity_advanced'])
        self.assertEqual(delivered['opportunity_stage'], 'trial')
        self.assertEqual(delivered['feedback_due_at'], '2026-10-13 10:00:00')
        self.assertIn(wait_id, delivered['closed_wait_task_ids'])
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'trial')
        wait = self.conn.execute("SELECT status FROM tasks WHERE id=?", (wait_id,)).fetchone()
        self.assertEqual(wait['status'], 'done')
        feedback = self.conn.execute(
            """SELECT * FROM tasks WHERE opportunity_id=? AND status='open'
               AND task_type='opportunity_trial_feedback'""",
            (opp['id'],),
        ).fetchone()
        self.assertIsNotNone(feedback)
        self.assertEqual(feedback['due_date'], '2026-10-13 10:00:00')
        self.assertEqual(feedback['is_send'], 1)
        self.assertEqual(feedback['requires_approval'], 1)
        sample = OSSAMPLE.list_for_opportunity(self.conn, opp['id'])[0]
        self.assertEqual(sample['status'], 'delivered')
        self.assertEqual(sample['courier'], 'DHL')
        self.assertEqual(sample['tracking_no'], 'TRACK-001')

        completed = OSSAMPLE.complete_feedback(
            self.conn, sample_id, note='Customer feedback reviewed.', actor='test'
        )
        self.conn.commit()
        self.assertEqual(completed['status'], 'completed')
        feedback_after = self.conn.execute(
            "SELECT status,processing_state FROM tasks WHERE id=?", (feedback['id'],)
        ).fetchone()
        self.assertEqual(feedback_after['status'], 'done')
        self.assertEqual(feedback_after['processing_state'], 'done')
        self.assertEqual(OPS.get_opportunity(self.conn, opp['id'])['stage'], 'trial')


if __name__ == '__main__':
    unittest.main()
