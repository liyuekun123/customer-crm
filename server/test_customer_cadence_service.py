import datetime
import os
import tempfile
import unittest
import unittest.mock

import db
import customer_cadence_service as CCS
import task_completion_service as TCS
import referral_workflow_service as RFS


class CustomerCadenceServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="cadence-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self._customer("CUS-C1", status="已发邮件", country="中国", tz="Asia/Shanghai")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _customer(self, cid, *, status, country="中国", tz="Asia/Shanghai"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,country,tz,priority,created_at,updated_at)
               VALUES(?,?,?,?,?,'A',?,?)""",
            (cid, f"Customer {cid}", status, country, tz, now, now),
        )

    def _out(self, eid, cid, at, channel="email"):
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(?,?,?,'out','首轮开发',?,'S','B',?)""",
            (eid, cid, channel, at, at),
        )
        self.conn.execute(
            "UPDATE customers SET first_touch_at=COALESCE(first_touch_at,?),last_touch_at=? WHERE id=?",
            (at, at, cid),
        )

    def _reply(self, eid, cid, at):
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(?,?,'email','in','客户回复',?,'Re','Reply',?)""",
            (eid, cid, at, at),
        )

    def test_first_touch_gets_d3_followup_on_next_customer_workday(self):
        self._out("EVT-C1", "CUS-C1", "2026-10-01 10:00:00")
        self.conn.commit()
        out = CCS.ensure_customer_task(
            self.conn, "CUS-C1", as_of=datetime.datetime(2026, 10, 2, 17, 0, 0)
        )
        self.assertTrue(out["created"])
        self.assertEqual(out["stage"], "第7天")
        self.assertEqual(out["due_date"], "2026-10-08 09:00")
        task = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (out["task_id"],)).fetchone())
        self.assertEqual(task["task_type"], "no_reply_followup")
        self.assertEqual(task["auto_policy"], "prepare_followup")
        self.assertEqual(task["requires_approval"], 1)
        self.assertEqual(task["status"], "open")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_friday_first_touch_uses_wednesday_third_customer_workday(self):
        self._customer("CUS-FRI", status="已发邮件",
                       country="印度尼西亚", tz="Asia/Jakarta")
        self._out("EVT-FRI", "CUS-FRI", "2026-10-23 16:56:25")
        self.conn.commit()
        plan = CCS.plan_customer(
            self.conn, "CUS-FRI", as_of=datetime.datetime(2026, 10, 26, 10, 0))
        self.assertTrue(plan["eligible"])
        # Cadence v3: Indonesia is a fast market (tier B x0.85 -> day 6).
        self.assertEqual(plan["stage"]["label"], "第6天")
        self.assertEqual(plan["due_date"], "2026-10-29 10:00")
        with unittest.mock.patch.dict(os.environ, {"CRM_CADENCE_V3": "0"}):
            legacy = CCS.plan_customer(
                self.conn, "CUS-FRI", as_of=datetime.datetime(2026, 10, 26, 10, 0))
        self.assertEqual(legacy["stage"]["label"], "第7天")
        self.assertEqual(legacy["due_date"], "2026-10-30 10:00")
        self.assertEqual(CCS._elapsed_workdays(
            plan["customer"], "2026-10-23 16:56:25",
            datetime.datetime(2026, 10, 26, 10)), 1)
        self.assertEqual(CCS._elapsed_workdays(
            plan["customer"], "2026-10-23 16:56:25",
            datetime.datetime(2026, 10, 28, 10)), 3)

    def test_business_day_offset_skips_full_weekend_not_just_target_weekend(self):
        import services as SV
        self.assertEqual(SV.add_workdays(datetime.date(2026, 10, 23), 1),
                         datetime.date(2026, 10, 26))
        self.assertEqual(SV.add_workdays(datetime.date(2026, 10, 23), 3),
                         datetime.date(2026, 10, 28))
        self.assertEqual(SV.add_workdays(datetime.date(2026, 10, 23), 5),
                         datetime.date(2026, 10, 30))
        self.assertEqual(SV.add_workdays(datetime.date(2026, 10, 23), 7),
                         datetime.date(2026, 11, 3))

    def test_workday_repair_moves_only_unapproved_records_and_is_idempotent(self):
        import cadence_business_day_repair_service as REPAIR
        import email_outbox_service as EOS
        self._out("EVT-FIX", "CUS-C1", "2026-10-23 16:00:00")
        first = CCS.ensure_customer_task(
            self.conn, "CUS-C1", as_of=datetime.datetime(2026, 10, 26, 10))
        self.assertTrue(first["created"])
        tid=first["task_id"]
        correct=self.conn.execute("SELECT due_date FROM tasks WHERE id=?",(tid,)).fetchone()[0]
        self.assertEqual(correct, "2026-10-30 09:00")
        self.conn.execute("UPDATE tasks SET due_date=?,trigger_at=?,next_worker_at=? WHERE id=?",
                          ("2026-10-26 09:00",)*3 + (tid,))
        outbox=dict(id="EML-FIX",customer_id="CUS-C1",task_id=tid,
                    status="awaiting_approval",approval_status="awaiting_approval",
                    send_at_beijing="2026-10-26 10:00",
                    to_addr="buyer@example.org",subject="Subject",body_text="Hello")
        outbox["content_hash"]=EOS.compute_content_hash(outbox)
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,status,
               approval_status,send_at_beijing,to_addr,subject,body_text,
               content_hash,created_at,updated_at)
               VALUES(:id,:customer_id,:task_id,:status,:approval_status,
                      :send_at_beijing,:to_addr,:subject,:body_text,:content_hash,
                      '2026-10-26 10:00','2026-10-26 10:00')""",outbox)
        self.conn.commit()
        before=REPAIR.reconcile(self.conn,dry_run=True)
        self.assertIn("EML-FIX",before["approval_drafts_adjusted"])
        self.assertEqual(self.conn.execute("SELECT due_date FROM tasks WHERE id=?",
                                         (tid,)).fetchone()[0],"2026-10-26 09:00")
        changed=REPAIR.reconcile(self.conn,dry_run=False)
        self.conn.commit()
        self.assertEqual(len(changed["moved"]),1)
        mail=dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FIX'").fetchone())
        self.assertEqual(mail["send_at_beijing"],"2026-10-30 09:00")
        self.assertEqual(mail["content_hash"],EOS.compute_content_hash(mail))
        self.assertEqual(mail["approval_status"],"awaiting_approval")
        self.assertEqual(self.conn.execute("SELECT trigger_at FROM tasks WHERE id=?",
                                         (tid,)).fetchone()[0],"2026-10-30 09:00")
        self.assertFalse(REPAIR.reconcile(self.conn,dry_run=False)["moved"])

    def test_whatsapp_transport_history_keeps_whatsapp_followup_channel(self):
        self._customer("CUS-WA", status="已发WhatsApp", country="印度尼西亚", tz="Asia/Jakarta")
        at = "2026-09-28 11:34:05"
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,
                 status,approval_status,content_hash,executed_at,created_at,updated_at
               ) VALUES(
                 'WAO-CAD','CUS-WA','Sales','6281257779171','Hello','2026-09-28 11:30',
                 'auto_send','sent','approved','wa-hash',?,?,?
               )""",
            (at, at, at),
        )
        self.conn.commit()
        history = CCS._outbound_history(self.conn, "CUS-WA")
        self.assertEqual(history["count"], 1)
        self.assertEqual(history["first_at"], at)
        self.assertEqual(history["last_channel"], "whatsapp")
        out = CCS.ensure_customer_task(
            self.conn, "CUS-WA", as_of=datetime.datetime(2026, 10, 5, 11, 0, 0)
        )
        self.assertTrue(out["created"])
        task = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (out["task_id"],)
        ).fetchone())
        import json
        self.assertEqual(task["auto_policy"], "prepare_whatsapp")
        self.assertEqual(json.loads(task["policy_json"])["channel"], "whatsapp")
        self.assertIn("跟进渠道：whatsapp", task["note"])

    def test_long_gap_skips_missed_stages_instead_of_replaying_them(self):
        self._out("EVT-OLD", "CUS-C1", "2026-09-10 10:00:00")
        self.conn.commit()
        plan = CCS.plan_customer(
            self.conn, "CUS-C1", as_of=datetime.datetime(2026, 9, 30, 16, 0, 0)
        )
        self.assertTrue(plan["eligible"])
        self.assertEqual(plan["stage"]["label"], "第30天最后跟进")
        self.assertEqual(plan["stage"]["task_type"], "no_reply_followup")

    def test_real_reply_after_last_outbound_blocks_no_reply_cadence(self):
        self._out("EVT-O", "CUS-C1", "2026-09-25 10:00:00")
        self._reply("EVT-R", "CUS-C1", "2026-09-26 10:00:00")
        self.conn.commit()
        plan = CCS.plan_customer(
            self.conn, "CUS-C1", as_of=datetime.datetime(2026, 10, 2, 17, 0, 0)
        )
        self.assertFalse(plan["eligible"])
        self.assertEqual(plan["reason"], "real_reply_after_last_outbound")

    def test_reconcile_repairs_stale_pending_status_from_sent_evidence(self):
        self._customer("CUS-P", status="待审批")
        self._out("EVT-P", "CUS-P", "2026-09-30 10:00:00")
        self.conn.commit()
        out = CCS.reconcile_all(
            self.conn, as_of=datetime.datetime(2026, 10, 2, 17, 0, 0)
        )
        self.assertIn("CUS-P", {x["customer_id"] for x in out["repaired_statuses"]})
        row = self.conn.execute("SELECT status FROM customers WHERE id='CUS-P'").fetchone()
        self.assertEqual(row["status"], "已发邮件")
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM tasks WHERE customer_id='CUS-P' AND status='open'"
        ).fetchone())

    def test_transport_history_counts_later_send_even_if_crm_event_id_reuses_first_event(self):
        self._customer("CUS-REUSE", status="已发邮件", country="意大利", tz="Europe/Rome")
        self._out("EVT-REUSE-FIRST", "CUS-REUSE", "2026-09-24 17:30:01")
        now = "2026-10-02 20:00:00"
        for row in (
            ("EML-REUSE-1", "2026-09-24 17:30:01", "<first@example.com>"),
            ("EML-REUSE-2", "2026-10-02 19:50:01", "<followup@example.com>"),
        ):
            self.conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,
                     content_hash,sent_at,smtp_message_id,crm_event_id,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'sent','approved',?,?,?,?,?,?)""",
                (
                    row[0], "CUS-REUSE", "buyer@example.com", "Subject", "Body",
                    row[0] + "-hash", row[1], row[2], "EVT-REUSE-FIRST", row[1], row[1],
                ),
            )
        self.conn.commit()
        history = CCS._outbound_history(self.conn, "CUS-REUSE")
        self.assertEqual(history["count"], 2)
        self.assertEqual(history["first_at"], "2026-09-24 17:30:01")
        self.assertEqual(history["last_at"], "2026-10-02 19:50:01")
        stage = CCS._stage_for(history, datetime.datetime(2026, 10, 2, 20, 0, 0))
        self.assertEqual(stage["label"], "第15天")
        customer = dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-REUSE'").fetchone())
        self.assertGreater(CCS._due_for(customer, history, stage), "2026-10-02 19:50")

    def test_consumed_followup_stage_unified_d7_d15_d30_boundaries(self):
        first="2026-10-01 10:00:00"
        import datetime
        base=datetime.datetime(2026,10,1,10)
        for day,expected in ((3,1),(7,1),(8,1),(14,1),
                             (15,2),(16,2),(29,2),(30,3),(31,3),
                             (89,3),(90,4)):
            sent=(base+datetime.timedelta(days=day)).strftime("%Y-%m-%d %H:%M:%S")
            history={"count":2,"first_at":first,"last_at":sent,
                     "points":[{"at":first},{"at":sent}]}
            self.assertEqual(CCS._consumed_followup_stage(history),expected,
                             f"Day {day} must consume the correct D7/D15/D30 window")


    def test_followup_sent_inside_d3_window_advances_to_d7_stage(self):
        self._customer("CUS-D3", status="已发邮件", country="中国", tz="Asia/Shanghai")
        self._out("EVT-D3-FIRST", "CUS-D3", "2026-10-01 10:00:00")
        self._out("EVT-D3-FOLLOW", "CUS-D3", "2026-10-04 10:00:00")
        self.conn.commit()
        history = CCS._outbound_history(self.conn, "CUS-D3")
        self.assertEqual(CCS._consumed_followup_stage(history), 1)
        stage = CCS._stage_for(history, datetime.datetime(2026, 10, 4, 12, 0, 0))
        self.assertEqual(stage["label"], "第15天")

    def test_administrative_other_event_is_not_cadence_outbound(self):
        self._customer("CUS-ADMIN", status="已发邮件")
        now = "2026-10-01 10:00:00"
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,summary,body,outcome,source,created_at
               ) VALUES(
                 'EVT-ADMIN','CUS-ADMIN','other','out','准备','2026-09-10 10:00:00',
                 '取消重复开发','历史记录确认已发送','仅为行政说明',NULL,'历史导入',?
               )""",
            (now,),
        )
        self.conn.commit()
        self.assertIsNone(CCS._outbound_history(self.conn, "CUS-ADMIN"))

    def test_complete_send_task_does_not_reuse_prior_send_anchor_as_new_timeline_event(self):
        self._out("EVT-PRIOR-SEND", "CUS-C1", "2026-09-24 10:00:00")
        created = "2026-09-28 10:00:00"
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,note,is_send,
                 sent_event_id,created_at,updated_at
               ) VALUES(
                 'TSK-FOLLOWUP-ANCHOR','CUS-C1','Follow up','2026-10-02 10:00',
                 'follow_up','open','',1,'EVT-PRIOR-SEND',?,?
               )""",
            (created, created),
        )
        self.conn.commit()
        result = TCS.complete_send_task(
            self.conn,
            "TSK-FOLLOWUP-ANCHOR",
            sent_at="2026-10-02 19:50:01",
            channel="email",
            event_type="跟进",
            subject="New follow-up",
            body="New body",
            message_id="<new-followup@example.com>",
            update_status="已发邮件",
            actor="test",
        )
        self.assertNotEqual(result["event_id"], "EVT-PRIOR-SEND")
        event = self.conn.execute(
            "SELECT * FROM events WHERE id=?", (result["event_id"],)
        ).fetchone()
        self.assertEqual(event["occurred_at_bj"], "2026-10-02 19:50:01")
        self.assertEqual(event["message_id"], "<new-followup@example.com>")
        self.assertEqual(event["event_type"], "跟进")
        task = self.conn.execute(
            "SELECT sent_event_id FROM tasks WHERE id='TSK-FOLLOWUP-ANCHOR'"
        ).fetchone()
        self.assertEqual(task["sent_event_id"], result["event_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM events WHERE customer_id='CUS-C1' AND channel='email' AND direction='out'"
            ).fetchone()[0],
            2,
        )

    def test_complete_send_task_second_callback_does_not_duplicate_done_audit(self):
        now = "2026-10-01 10:00:00"
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,note,is_send,
                 created_at,updated_at
               ) VALUES('TSK-IDEMP','CUS-C1','Follow up','2026-10-01 10:00',
                        'follow_up','open','',1,?,?)""",
            (now, now),
        )
        self.conn.commit()
        first = TCS.complete_send_task(
            self.conn, "TSK-IDEMP", sent_at=now, channel="email",
            event_type="跟进", subject="Follow up", body="Body",
            message_id="<idem@example.com>", actor="test",
        )
        second = TCS.complete_send_task(
            self.conn, "TSK-IDEMP", sent_at=now, channel="email",
            event_type="跟进", subject="Follow up", body="Body",
            message_id="<idem@example.com>", actor="test",
        )
        self.assertEqual(second["event_id"], first["event_id"])
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='tasks' AND entity_id='TSK-IDEMP' AND field='status'
                     AND new_value='done' AND reason='预约发送完成'"""
            ).fetchone()[0],
            1,
        )

    def test_complete_send_task_creates_structured_cadence_successor(self):
        now = "2026-10-01 10:00:00"
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,note,is_send,
                 created_at,updated_at
               ) VALUES('TSK-FIRST','CUS-C1','首轮开发','2026-10-01 10:00',
                        'action','open','agent initial',1,?,?)""",
            (now, now),
        )
        self.conn.commit()
        result = TCS.complete_send_task(
            self.conn, "TSK-FIRST", sent_at=now, channel="email",
            event_type="首轮开发", update_status="已发邮件", actor="test",
        )
        self.assertTrue(result["next_task_id"])
        nxt = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (result["next_task_id"],)
        ).fetchone())
        self.assertEqual(nxt["task_type"], "no_reply_followup")
        self.assertEqual(nxt["status"], "open")
        self.assertIn("第7天", nxt["action"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

    def _manual_task(self, tid, action, task_type, note=""):
        now = "2026-10-03 10:00:00"
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,kind,status,note,is_send,priority,task_type,
                 processing_state,created_at,updated_at
               ) VALUES(?, 'CUS-C1', ?, 'action', 'open', ?, 0, 'A', ?, 'needs_human', ?, ?)""",
            (tid, action, note, task_type, now, now),
        )
        self.conn.commit()

    def test_phone_referral_structured_result_creates_event_and_contact_research_only(self):
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,phone,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-PHONE','CUS-C1','Main Office','+911234567890',1,0,0)"""
        )
        self._manual_task(
            "TSK-PHONE-REF", "Call customer and ask for procurement referral", "phone_manual"
        )
        out = TCS.complete_manual_task(
            self.conn, "TSK-PHONE-REF",
            manual_result="phone_referral_received",
            occurred_at="2026-10-03 10:15:00",
            contact_id="CON-PHONE",
            result_note="Referred to Priya Sharma, Procurement Manager, priya@example.com, +919876543210",
            actor="test",
        )
        self.assertEqual(out["manual_result"], "phone_referral_received")
        self.assertFalse(out["sent"])
        task = self.conn.execute("SELECT * FROM tasks WHERE id='TSK-PHONE-REF'").fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["processing_state"], "done")
        event = dict(self.conn.execute("SELECT * FROM events WHERE id=?", (out["event_id"],)).fetchone())
        self.assertEqual(event["channel"], "phone")
        self.assertEqual(event["event_type"], "转介")
        self.assertEqual(event["source"], "电话人工执行登记")
        self.assertIn("Priya Sharma", event["outcome"])
        nxt = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (out["next_task_id"],)).fetchone())
        self.assertEqual(nxt["task_type"], "contact_research")
        self.assertEqual(nxt["is_send"], 0)
        self.assertEqual(nxt["auto_policy"], "research_contact")
        self.assertIn("Priya Sharma", nxt["note"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_phone_referral_same_domain_mx_valid_auto_handoffs_to_referral_provider_task(self):
        self.conn.execute(
            "UPDATE customers SET domain='example.com' WHERE id='CUS-C1'"
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,phone,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-PHONE-AUTO','CUS-C1','Main Office','+911234567890',1,0,0)"""
        )
        self._manual_task(
            "TSK-PHONE-AUTO", "Call customer and ask for procurement referral", "phone_manual"
        )
        old_check = RFS.EC.check
        RFS.EC.check = lambda email, check_mx=True: {
            "email": email, "syntax_ok": True, "mx_status": "ok",
            "mx_records": ["mx.example.com"], "result": "通过", "note": "test MX ok",
        }
        try:
            out = TCS.complete_manual_task(
                self.conn, "TSK-PHONE-AUTO",
                manual_result="phone_referral_received",
                occurred_at="2026-10-03 10:15:00",
                contact_id="CON-PHONE-AUTO",
                result_note="Priya Sharma, Procurement Manager, priya.sharma@example.com, +919876543210",
                actor="test",
            )
        finally:
            RFS.EC.check = old_check
        handoff = out["referral_handoff"]
        self.assertEqual(handoff["status"], "auto_applied_no_draft")
        self.assertEqual(out["next_task_id"], handoff["task_id"])
        contact = dict(self.conn.execute(
            "SELECT * FROM contacts WHERE id=?", (handoff["contact_id"],)
        ).fetchone())
        self.assertEqual(contact["email"], "priya.sharma@example.com")
        self.assertEqual(contact["role_class"], "procurement")
        self.assertEqual(contact["phone"], "+919876543210")
        self.assertIsNone(contact["whatsapp"])
        self.assertEqual(contact["verify_result"], "通过")
        nxt = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (out["next_task_id"],)
        ).fetchone())
        self.assertEqual(nxt["task_type"], "referral_followup")
        self.assertEqual(nxt["auto_policy"], "prepare_referral")
        self.assertEqual(nxt["is_send"], 1)
        self.assertEqual(nxt["processing_state"], "idle")
        self.assertIn(f"referral_contact_id={contact['id']}", nxt["note"])
        detection = dict(self.conn.execute(
            "SELECT * FROM referral_detection WHERE id=?", (handoff["detection_id"],)
        ).fetchone())
        self.assertEqual(detection["source_channel"], "phone")
        self.assertEqual(detection["status"], "auto_applied_no_draft")
        self.assertEqual(detection["task_id"], nxt["id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)

    def test_phone_referral_requires_factual_referral_details(self):
        self._manual_task("TSK-PHONE-EMPTY", "Call for referral", "phone_manual")
        with self.assertRaises(TCS.TaskCompletionError) as ctx:
            TCS.complete_manual_task(
                self.conn, "TSK-PHONE-EMPTY",
                manual_result="phone_referral_received",
                result_note="",
                actor="test",
            )
        self.assertEqual(ctx.exception.status_code, 400)
        row = self.conn.execute("SELECT status FROM tasks WHERE id='TSK-PHONE-EMPTY'").fetchone()
        self.assertEqual(row["status"], "open")

    def test_linkedin_not_accepted_closes_manual_check_without_fake_outbound_event(self):
        self._manual_task(
            "TSK-LI-CHECK", "Check LinkedIn connection", "human_review",
            "【LinkedIn连接邀请等待】\n通过后消息：Thanks for connecting.",
        )
        before_events = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        out = TCS.complete_manual_task(
            self.conn, "TSK-LI-CHECK",
            manual_result="linkedin_connection_not_accepted",
            occurred_at="2026-10-03 10:20:00",
            actor="test",
        )
        self.assertIsNone(out["event_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before_events)
        nxt = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (out["next_task_id"],)).fetchone())
        self.assertEqual(nxt["task_type"], "low_frequency_review")
        self.assertEqual(nxt["is_send"], 0)
        self.assertIn("尚未接受", nxt["note"])

    def test_web_form_failed_creates_contact_research_without_fake_submission_event(self):
        self._manual_task("TSK-WEB", "Submit official contact form", "web_form_manual")
        before_events = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        out = TCS.complete_manual_task(
            self.conn, "TSK-WEB", manual_result="web_form_failed",
            occurred_at="2026-10-03 10:25:00", result_note="CAPTCHA kept failing", actor="test",
        )
        self.assertIsNone(out["event_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], before_events)
        nxt = dict(self.conn.execute("SELECT * FROM tasks WHERE id=?", (out["next_task_id"],)).fetchone())
        self.assertEqual(nxt["task_type"], "contact_research")
        self.assertEqual(nxt["is_send"], 0)
        self.assertIn("CAPTCHA", nxt["note"])

    def test_manual_result_ui_exposes_channel_specific_outcomes(self):
        from pathlib import Path
        web = (Path(__file__).parent.parent / "web" / "app.js").read_text(encoding="utf-8")
        index = (Path(__file__).parent.parent / "web" / "index.html").read_text(encoding="utf-8")
        for token in (
            "phone_referral_received", "phone_invalid_number", "web_form_submitted",
            "linkedin_connection_not_accepted", "s_manual_result", "s_result_note",
        ):
            self.assertIn(token, web)
        self.assertIn("manual_result: manualResult", web)
        self.assertIn('/app.js?v=', index)

    def test_linkedin_connection_request_creates_linkedin_event_and_acceptance_check(self):
        now = "2026-10-02 21:57:00"
        self.conn.execute(
            "UPDATE customers SET country='印度',tz='Asia/Kolkata' WHERE id='CUS-C1'"
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,role,role_class,notes,is_primary,is_fallback,is_do_not_send)
               VALUES('CON-LI','CUS-C1','Ravindra Example','Operations','管理/采购链',?,0,0,0)""",
            ("LinkedIn: https://www.linkedin.com/in/ravindra-example",),
        )
        note = (
            "【LinkedIn AI准备】\n"
            "LinkedIn：https://www.linkedin.com/in/ravindra-example\n"
            "连接邀请备注：Hi Ravindra, I would value connecting regarding the right sourcing contact.\n"
            "通过后消息：Hi Ravindra, thanks for connecting. Could you point me to the sourcing colleague?\n"
            "安全边界：仅供人工LinkedIn执行。"
        )
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,kind,status,note,is_send,priority,created_at,updated_at)
               VALUES('TSK-LI','CUS-C1','通过LinkedIn联系Ravindra Example','waiting','open',?,1,'A',?,?)""",
            (note, now, now),
        )
        self.conn.commit()

        result = TCS.complete_send_task(
            self.conn, "TSK-LI", sent_at=now, channel="linkedin",
            event_type="跟进", contact_id="CON-LI",
            body="Hi Ravindra, I would value connecting regarding the right sourcing contact.",
            linkedin_result="connection_request_sent", actor="test",
        )
        event = dict(self.conn.execute(
            "SELECT * FROM events WHERE id=?", (result["event_id"],)
        ).fetchone())
        self.assertEqual(event["channel"], "linkedin")
        self.assertEqual(event["contact_id"], "CON-LI")
        self.assertEqual(event["source"], "LinkedIn人工执行登记")
        self.assertIn("连接邀请", event["outcome"])
        nxt = dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (result["next_task_id"],)
        ).fetchone())
        self.assertEqual(nxt["task_type"], "human_review")
        self.assertEqual(nxt["status"], "open")
        self.assertEqual(nxt["is_send"], 1)
        self.assertEqual(nxt["processing_state"], "idle")
        self.assertIn("LinkedIn连接状态", nxt["action"])
        self.assertIn("通过后消息：Hi Ravindra", nxt["note"])
        self.assertIn("安全边界：", nxt["note"])
        self.assertIn('"channel":"linkedin"', nxt["policy_json"])
        self.assertEqual(nxt["due_date"], "2026-10-07 11:30")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)


    def test_effective_reply_closes_quiet_close_but_preserves_generic_low_frequency(self):
        import inbound_reply_task_service as IRT
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,is_send,task_type,note,
                 processing_state,worker_state,created_at,updated_at
               ) VALUES(
                 'TSK-QC','CUS-C1','第30天安静收尾：无新增价值则转低频维护',
                 '2026-10-21 15:00','waiting','open',0,'low_frequency_review',?,
                 'idle','pending',?,?
               )""",
            ("【系统节奏任务 customer-cadence-v2】第30天 节点。", now, now),
        )
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,is_send,task_type,note,
                 processing_state,worker_state,created_at,updated_at
               ) VALUES(
                 'TSK-LF','CUS-C1','低频复核客户是否有新项目',
                 '2026-11-20 15:00','waiting','open',0,'low_frequency_review','长期维护',
                 'idle','pending',?,?
               )""",
            (now, now),
        )
        self._reply('EVT-QC-REPLY','CUS-C1','2026-10-07 18:19:48')
        self.conn.commit()

        out = IRT.close_stale_no_reply_tasks(
            self.conn, 'CUS-C1', reply_event_id='EVT-QC-REPLY',
            reply_at_bj='2026-10-07 18:19:48', actor='test',
        )
        quiet = self.conn.execute("SELECT status,processing_state FROM tasks WHERE id='TSK-QC'").fetchone()
        generic = self.conn.execute("SELECT status FROM tasks WHERE id='TSK-LF'").fetchone()
        audit = self.conn.execute(
            "SELECT reason FROM change_log WHERE entity='tasks' AND entity_id='TSK-QC' AND field='status' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(quiet['status'], 'done')
        self.assertEqual(quiet['processing_state'], 'done')
        self.assertEqual(generic['status'], 'open')
        self.assertIn('TSK-QC', out['quietCloseClosed'])
        self.assertIn('有效回复 EVT-QC-REPLY', audit['reason'])

    def test_active_opportunity_blocks_silence_cadence_planning(self):
        self._out('EVT-OPP-OUT','CUS-C1','2026-09-01 10:00:00')
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,created_at,updated_at
               ) VALUES('OPP-ACTIVE','CUS-C1','Active buyer project','qualified','normal',?,?)""",
            (now, now),
        )
        self.conn.commit()
        plan = CCS.plan_customer(
            self.conn, 'CUS-C1', as_of=datetime.datetime(2026,10,7,12,0,0)
        )
        self.assertFalse(plan['eligible'])
        self.assertEqual(plan['reason'], 'active_opportunity_exists')

    def test_creating_opportunity_closes_existing_quiet_close(self):
        import opportunity_service as OS
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,is_send,task_type,note,
                 processing_state,worker_state,created_at,updated_at
               ) VALUES(
                 'TSK-QC-OPP','CUS-C1','第30天安静收尾：无新项目则低频维护',
                 '2026-10-21 15:00','waiting','open',0,'low_frequency_review',?,
                 'idle','pending',?,?
               )""",
            ("【系统节奏任务 customer-cadence-v2】第30天 节点。", now, now),
        )
        self.conn.commit()
        opp = OS.create_opportunity(
            self.conn, 'CUS-C1', title='Potential AO requirement', stage='new', actor='test'
        )
        task = self.conn.execute("SELECT status FROM tasks WHERE id='TSK-QC-OPP'").fetchone()
        audit = self.conn.execute(
            "SELECT reason FROM change_log WHERE entity='tasks' AND entity_id='TSK-QC-OPP' AND field='status' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(task['status'], 'done')
        self.assertIn(opp['id'], audit['reason'])
        self.assertIn('活跃潜在商机', audit['reason'])



    def test_existing_exact_cadence_task_is_noop_and_does_not_repeat_creation_audit(self):
        self._out("EVT-IDEMP-CAD", "CUS-C1", "2026-10-01 10:00:00")
        self.conn.commit()
        first = CCS.ensure_customer_task(
            self.conn, "CUS-C1", as_of=datetime.datetime(2026, 10, 2, 17, 0, 0)
        )
        self.assertTrue(first["created"])
        self.conn.commit()
        task_id = first["task_id"]
        self.conn.execute(
            "UPDATE tasks SET status='done',done_at='2026-10-03 10:00:00' WHERE id=?",
            (task_id,),
        )
        self.conn.commit()

        second = CCS.ensure_customer_task(
            self.conn, "CUS-C1", as_of=datetime.datetime(2026, 10, 3, 17, 0, 0)
        )
        self.assertFalse(second["created"])
        self.assertEqual(second["reason"], "exact_task_already_exists")
        self.assertEqual(second["task_id"], task_id)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-C1' AND action=? AND due_date=?",
                (first["stage"] and self.conn.execute("SELECT action FROM tasks WHERE id=?", (task_id,)).fetchone()[0], first["due_date"]),
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='tasks' AND entity_id=?
                     AND reason LIKE 'customer-cadence-v2: 自动补齐客户跟进周期%'""",
                (task_id,),
            ).fetchone()[0],
            1,
        )


if __name__ == "__main__":
    unittest.main()
