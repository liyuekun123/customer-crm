import os
import tempfile
import unittest
import json
from unittest.mock import patch

import db
import web_push_service as PUSH


class WebPushPhase1Tests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="crm-web-push-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,priority,excluded,created_at,updated_at)
               VALUES ('CUS-PUSH','Push Customer','已发邮件','A',0,?,?)""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_phase1_sources_only_and_p1_wins_over_needs_human(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox
               (id,customer_id,to_addr,subject,status,approval_status,created_at,updated_at)
               VALUES ('EML-PUSH','CUS-PUSH','buyer@example.com','AO-1010 quote',
                       'awaiting_approval','awaiting_approval',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks
               (id,customer_id,action,kind,status,is_send,priority,note,
                processing_state,created_at,updated_at)
               VALUES ('TSK-H','CUS-PUSH','Review reply','action','open',0,'A','',
                       'needs_human',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks
               (id,customer_id,action,kind,status,is_send,priority,note,
                processing_state,created_at,updated_at)
               VALUES ('TSK-P1','CUS-PUSH','Confirm whether sent','action','open',0,'A',
                       '【系统高风险异常待处理】\\n异常键：email:EML-PUSH',
                       'needs_human',?,?)""",
            (now, now),
        )
        self.conn.commit()

        sources = PUSH._active_sources(self.conn)
        self.assertIn("approval:email:EML-PUSH", sources)
        self.assertIn("needs-human:TSK-H", sources)
        self.assertIn("p1:TSK-P1", sources)
        self.assertNotIn("needs-human:TSK-P1", sources)
        self.assertEqual(PUSH.active_badge_count(self.conn), 1)

    def test_lanjing_push_titles_do_not_use_retired_luoke_brand(self):
        now=db.now_str()
        self.conn.execute('''INSERT INTO email_outbox
          (id,customer_id,to_addr,subject,status,approval_status,created_at,updated_at)
          VALUES('EML-PUSH-BRAND','CUS-PUSH','buyer@example.test','Synthetic',
                 'awaiting_approval','awaiting_approval',?,?)''',(now,now))
        self.conn.commit()
        with patch.object(PUSH.BRAND,'PUBLIC_BRAND','lanjing'):
            active=PUSH._active_sources(self.conn)
            self.assertEqual(active['approval:email:EML-PUSH-BRAND']['title'],
                             '澜晶 CRM · 新待审批邮件')
        with patch.object(PUSH.BRAND,'PUBLIC_BRAND','luoke'):
            active=PUSH._active_sources(self.conn)
            self.assertEqual(active['approval:email:EML-PUSH-BRAND']['title'],
                             'Luoke CRM · 新待审批邮件')

    def test_push_payload_contains_real_badge_count(self):
        captured = {}

        class Response:
            status_code = 201

        def fake_webpush(**kwargs):
            captured.update(kwargs)
            return Response()

        delivery = {
            "title": "Luoke CRM · 新待审批邮件",
            "body": "需要审核",
            "source_key": "approval:email:EML-X",
            "target_url": "/?view=approvals#approvals",
            "category": "approval",
            "priority": 2,
            "badge_count": 7,
            "endpoint": "https://push.example.test/sub",
            "p256dh": "p",
            "auth": "a",
        }
        with patch.object(PUSH, "webpush", side_effect=fake_webpush):
            ok, code, error = PUSH._send_one(delivery, "private-key")
        self.assertTrue(ok)
        self.assertEqual(code, 201)
        self.assertIsNone(error)
        payload = json.loads(captured["data"])
        self.assertEqual(payload["badge_count"], 7)

    def test_subscription_does_not_receive_preexisting_active_baseline(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks
               (id,customer_id,action,kind,status,is_send,priority,note,
                processing_state,created_at,updated_at)
               VALUES ('TSK-OLD','CUS-PUSH','Old human gate','action','open',0,'A','',
                       'needs_human',?,?)""",
            (now, now),
        )
        PUSH.reconcile_sources(self.conn, queue=False)
        # Force the subscription one second later in lexical timestamp ordering.
        self.conn.execute(
            """INSERT INTO web_push_subscriptions
               (id,endpoint,p256dh,auth,enabled,failure_count,created_at,updated_at)
               VALUES ('WPS-T','https://push.example.test/sub','p','a',1,0,
                       '9999-12-31 23:59:59','9999-12-31 23:59:59')"""
        )
        queued = PUSH._queue_deliveries(self.conn)
        self.assertEqual(queued, 0)

    def test_reactivation_creates_a_new_activation(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks
               (id,customer_id,action,kind,status,is_send,priority,note,
                processing_state,created_at,updated_at)
               VALUES ('TSK-R','CUS-PUSH','Human gate','action','open',0,'A','',
                       'needs_human',?,?)""",
            (now, now),
        )
        PUSH.reconcile_sources(self.conn, queue=False)
        first = dict(self.conn.execute(
            "SELECT activation_no FROM web_push_alert_state WHERE source_key='needs-human:TSK-R'"
        ).fetchone())
        self.conn.execute("UPDATE tasks SET status='done' WHERE id='TSK-R'")
        PUSH.reconcile_sources(self.conn, queue=False)
        self.conn.execute(
            "UPDATE tasks SET status='open',processing_state='needs_human' WHERE id='TSK-R'"
        )
        PUSH.reconcile_sources(self.conn, queue=False)
        second = dict(self.conn.execute(
            "SELECT activation_no,active FROM web_push_alert_state WHERE source_key='needs-human:TSK-R'"
        ).fetchone())
        self.assertEqual(first["activation_no"], 1)
        self.assertEqual(second["activation_no"], 2)
        self.assertEqual(second["active"], 1)

    def test_supply_human_notifications_join_existing_p1_needs_human_push(self):
        now=db.now_str()
        rows=(
            ("NTF-S1","acquisition_supply_stalled","error","Supply stalled","stalled body","acquisition-supply:stalled:2026-10-06"),
            ("NTF-S2","acquisition_quality_starvation","warning","Quality starvation","quality body","acquisition-supply:quality-starvation:x"),
            ("NTF-S3","acquisition_evidence_bottleneck","warning","Evidence","evidence body","acquisition-supply:evidence-bottleneck:x"),
        )
        for row in rows:
            self.conn.execute(
                """INSERT INTO crm_notifications(
                   id,kind,severity,title,body,dedupe_key,is_read,is_resolved,
                   occurrence_count,last_occurred_at,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,0,0,1,?,?,?)""",
                (*row,now,now,now),
            )
        self.conn.commit()
        sources=PUSH._active_sources(self.conn)
        self.assertIn("p1:supply:NTF-S1",sources)
        self.assertEqual(sources["p1:supply:NTF-S1"]["category"],"p1")
        self.assertIn("needs-human:supply:NTF-S2",sources)
        self.assertEqual(sources["needs-human:supply:NTF-S2"]["category"],"needs_human")
        self.assertNotIn("needs-human:supply:NTF-S3",sources)
        self.assertNotIn("p1:supply:NTF-S3",sources)
        self.assertEqual(PUSH.active_badge_count(self.conn),0)

    def test_supply_needs_human_notification_queues_real_device_delivery(self):
        self.conn.execute(
            """INSERT INTO web_push_subscriptions(
               id,endpoint,p256dh,auth,enabled,failure_count,created_at,updated_at
               ) VALUES('WPS-SUPPLY','https://push.example.test/supply','p','a',1,0,
                        '2000-01-01 00:00:00','2000-01-01 00:00:00')"""
        )
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO crm_notifications(
               id,kind,severity,title,body,dedupe_key,is_read,is_resolved,
               occurrence_count,last_occurred_at,created_at,updated_at
               ) VALUES('NTF-SUPPLY-H','acquisition_quality_starvation','warning',
                        'Quality needs review','Manual tuning needed',
                        'acquisition-supply:quality-starvation:demo',0,0,1,?,?,?)""",
            (now,now,now),
        )
        out=PUSH.reconcile_sources(self.conn,queue=True)
        self.conn.commit()
        self.assertEqual(out["queued"],1)
        state=self.conn.execute(
            "SELECT category,active FROM web_push_alert_state WHERE source_key='needs-human:supply:NTF-SUPPLY-H'"
        ).fetchone()
        self.assertEqual(state["category"],"needs_human")
        self.assertEqual(state["active"],1)
        delivery=self.conn.execute(
            """SELECT status FROM web_push_deliveries
               WHERE source_key='needs-human:supply:NTF-SUPPLY-H'
                 AND subscription_id='WPS-SUPPLY'"""
        ).fetchone()
        self.assertEqual(delivery["status"],"pending")


if __name__ == "__main__":
    unittest.main()
