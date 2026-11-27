from __future__ import annotations

import os
import tempfile
import unittest

import db
import whatsapp_history_sync as W


class WhatsAppHistorySyncTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="wa-history-sync-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db()
        self.histories = {}
        self.old_history_messages = W.WSC.history_messages
        W.WSC.history_messages = lambda phone_e164, limit=200: self.histories.get(W._digits(phone_e164), {"messages": []})

    def tearDown(self):
        W.WSC.history_messages = self.old_history_messages
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _customer(self, cid, name, *, status="背调中", tz="Asia/Shanghai", excluded=0,
                  first=None, last=None):
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO customers
                (id,name,status,tz,excluded,created_at,updated_at,first_touch_at,last_touch_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (cid, name, status, tz, excluded, now, now, first, last))
            conn.commit()
        finally:
            conn.close()

    def _contact(self, contact_id, customer_id, name, *, whatsapp=None, phone=None, email=None):
        conn = db.get_conn()
        try:
            conn.execute("INSERT INTO contacts(id,customer_id,name,whatsapp,phone,email) VALUES(?,?,?,?,?,?)",
                         (contact_id, customer_id, name, whatsapp, phone, email))
            conn.commit()
        finally:
            conn.close()

    def test_unique_exact_match_imports_once_and_advances_customer(self):
        self._customer("CUS-T1", "Chempo Test", status="已发WhatsApp", tz="Asia/Ho_Chi_Minh",
                       first="2026-09-01 09:00:00", last="2026-09-14 12:00:00")
        self._contact("CON-T1", "CUS-T1", "Pham Test", whatsapp="+84912678553")
        self.histories["84912678553"] = {"messages": [
            {"direction": "inbound", "messageKey": "m1", "timestamp": "下午2:46, 2026年9月18日",
             "type": "text", "text": "Please send TDS."},
            {"direction": "outbound", "messageKey": "m2", "timestamp": "下午2:47, 2026年9月18日",
             "type": "text", "text": "Sure."},
        ]}

        first = W.import_inbound("84912678553")
        self.assertEqual(first["imported"], 1)
        self.assertEqual(first["candidateCount"], 1)
        self.assertEqual(first["statusAdvanced"], 1)
        self.assertEqual(first["replyTasksCreated"], 1)
        self.assertEqual(len(first["replyTaskIds"]), 1)

        conn = db.get_conn()
        try:
            event = conn.execute("SELECT * FROM events WHERE message_id='m1'").fetchone()
            customer = conn.execute("SELECT status,last_touch_at FROM customers WHERE id='CUS-T1'").fetchone()
            staged = conn.execute("SELECT match_status,event_id FROM whatsapp_inbound WHERE message_key='m1'").fetchone()
            reply_task = conn.execute("SELECT * FROM tasks WHERE customer_id='CUS-T1' AND note LIKE '【客户新回复待处理】%'").fetchone()
            self.assertEqual(event["occurred_at_bj"], "2026-09-18 15:46:00")
            self.assertEqual(event["occurred_at_local"], "2026-09-18 14:46:00")
            self.assertEqual(event["tz"], "Asia/Ho_Chi_Minh")
            self.assertEqual(customer["status"], "已回复")
            self.assertEqual(customer["last_touch_at"], "2026-09-18 15:46:00")
            self.assertEqual(staged["match_status"], "imported")
            self.assertEqual(staged["event_id"], event["id"])
            self.assertEqual(reply_task["status"], "open")
            self.assertEqual(reply_task["kind"], "action")
            self.assertEqual(reply_task["is_send"], 0)
            self.assertEqual(reply_task["event_id"], event["id"])
        finally:
            conn.close()

        second = W.import_inbound("84912678553")
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["preservedImported"], 1)
        self.assertEqual(second["replyTasksCreated"], 0)
        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE message_id='m1'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-T1' AND note LIKE '【客户新回复待处理】%'").fetchone()[0], 1)
        finally:
            conn.close()

    def test_contact_card_metadata_is_preserved_in_staging_and_event(self):
        self._customer("CUS-CARD", "Cromaster Test", status="已发WhatsApp", tz="America/Sao_Paulo")
        self._contact("CON-CARD", "CUS-CARD", "Cromaster Commercial", whatsapp="+5511984891076")
        self.histories["5511984891076"] = {"messages": [
            {"direction": "inbound", "messageKey": "card-1", "timestamp": "下午9:38, 2026年9月28日",
             "type": "contact_card", "text": "Cromaster Compras",
             "metadata": {"cardType": "contact", "contactName": "Cromaster Compras", "phoneE164": "5511999998877"}},
        ]}

        out = W.import_inbound("5511984891076")
        self.assertEqual(out["imported"], 1)
        conn = db.get_conn()
        try:
            staged = conn.execute("SELECT * FROM whatsapp_inbound WHERE message_key='card-1'").fetchone()
            event = conn.execute("SELECT * FROM events WHERE message_id='card-1'").fetchone()
            self.assertEqual(staged["message_type"], "contact_card")
            self.assertIn("Cromaster Compras", staged["metadata_json"])
            self.assertIn("Shared contact: Cromaster Compras", event["body"])
            self.assertIn('"type": "contact_card"', event["attachments"])
            self.assertIn("5511999998877", event["attachments"])
        finally:
            conn.close()

    def test_existing_contact_card_event_is_enriched_in_place_when_phone_arrives_later(self):
        self._customer("CUS-CARD2", "Cromaster Test 2", status="已发WhatsApp", tz="America/Sao_Paulo")
        self._contact("CON-CARD2", "CUS-CARD2", "Cromaster Commercial", whatsapp="+5511984891076")
        self.histories["5511984891076"] = {"messages": [
            {"direction": "inbound", "messageKey": "card-late-phone", "timestamp": "晚上9:38, 2026年9月28日",
             "type": "contact_card", "text": "Cromaster Compras",
             "metadata": {"cardType": "contact", "contactName": "Cromaster Compras", "phoneE164": None}},
        ]}

        first = W.import_inbound("5511984891076")
        self.assertEqual(first["imported"], 1)
        conn = db.get_conn()
        try:
            event = conn.execute("SELECT * FROM events WHERE message_id='card-late-phone'").fetchone()
            first_event_id = event["id"]
            self.assertNotIn("5511983319285", event["attachments"] or "")
        finally:
            conn.close()

        self.histories["5511984891076"] = {"messages": [
            {"direction": "inbound", "messageKey": "card-late-phone", "timestamp": "晚上9:38, 2026年9月28日",
             "type": "contact_card", "text": "Cromaster Compras",
             "metadata": {"cardType": "contact", "contactName": "Cromaster Compras", "phoneE164": "5511983319285"}},
        ]}
        second = W.import_inbound("5511984891076")
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["preservedImported"], 1)
        conn = db.get_conn()
        try:
            event = conn.execute("SELECT * FROM events WHERE message_id='card-late-phone'").fetchone()
            staged = conn.execute("SELECT * FROM whatsapp_inbound WHERE message_key='card-late-phone'").fetchone()
            self.assertEqual(event["id"], first_event_id)
            self.assertIn("5511983319285", event["attachments"])
            self.assertIn("+5511983319285", event["body"])
            self.assertIn("5511983319285", staged["metadata_json"])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM events WHERE message_id='card-late-phone'").fetchone()[0], 1
            )
        finally:
            conn.close()

    def test_ui_time_artifact_is_staged_but_not_imported_as_reply(self):
        self._customer("CUS-TIME", "Time Artifact", status="已发WhatsApp", tz="America/Sao_Paulo")
        self._contact("CON-TIME", "CUS-TIME", "Referral", whatsapp="+5511984891076")
        self.histories["5511984891076"] = {"messages": [
            {"direction": "inbound", "messageKey": "contact-card-ui-time",
             "timestamp": "晚上9:38, 2026年9月28日", "type": "text", "text": "晚上9:38"},
        ]}
        result = W.import_inbound("5511984891076")
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["ignoredUiArtifacts"], 1)
        conn = db.get_conn()
        try:
            staged = conn.execute(
                "SELECT match_status,event_id FROM whatsapp_inbound WHERE message_key='contact-card-ui-time'"
            ).fetchone()
            self.assertEqual(staged["match_status"], "ignored_ui_artifact")
            self.assertIsNone(staged["event_id"])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM events WHERE customer_id='CUS-TIME'").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-TIME'").fetchone()[0], 0
            )
        finally:
            conn.close()

    def test_real_reply_closes_only_conditional_no_reply_followup(self):
        self._customer("CUS-R1", "Reply Task Test", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-R1", "CUS-R1", "Buyer", whatsapp="+8613800000000")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-R0", "CUS-R1", "whatsapp", "out", "跟进", "2026-09-20 10:00:00",
                 "sent", "test", "src-r0", now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-R1", "CUS-R1", "EVT-R0", "若无回复，2026-09-25 10:00 后续跟进：安静收尾",
                 "2026-09-25 10:00", "2026-09-20 10:01:00", "2026-09-20 10:01:00"))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',0,?,?)""",
                ("TSK-R2", "CUS-R1", "EVT-R0", "准备客户已要求的 TDS",
                 "2026-09-25 11:00", "2026-09-20 10:01:00", "2026-09-20 10:01:00"))
            conn.commit()
        finally:
            conn.close()
        self.histories["8613800000000"] = {"messages": [
            {"direction": "inbound", "messageKey": "r1", "timestamp": "2026-09-22 12:00:00",
             "type": "text", "text": "Please send TDS."},
        ]}

        result = W.import_inbound("8613800000000")
        self.assertEqual(result["tasksClosed"], 1)
        self.assertEqual(result["blockedRunningTasks"], [])
        conn = db.get_conn()
        try:
            conditional = conn.execute("SELECT status,done_at FROM tasks WHERE id='TSK-R1'").fetchone()
            normal = conn.execute("SELECT status FROM tasks WHERE id='TSK-R2'").fetchone()
            audit = conn.execute("SELECT reason FROM change_log WHERE entity='tasks' AND entity_id='TSK-R1' AND field='status'").fetchone()
            self.assertEqual(conditional["status"], "done")
            self.assertTrue(conditional["done_at"])
            self.assertEqual(normal["status"], "open")
            self.assertIn("原无回复条件不再成立", audit["reason"])
        finally:
            conn.close()

    def test_scheduled_dispatch_blocks_automatic_task_close(self):
        self._customer("CUS-R3", "Scheduled Reply Test", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-R3", "CUS-R3", "Buyer", whatsapp="+8613900000000")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-R3", "CUS-R3", "whatsapp", "out", "跟进", "2026-09-20 10:00:00",
                 "sent", "test", "src-r3", now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-R3", "CUS-R3", "EVT-R3", "若无回复，2026-09-25 10:00 后续跟进：发送短消息",
                 "2026-09-25 10:00", "2026-09-20 10:01:00", "2026-09-20 10:01:00"))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,'scheduled','approved',?,?,?)""",
                ("WAO-R3", "CUS-R3", "CON-R3", "TSK-R3", "Buyer", "+8613900000000", "follow up",
                 "2026-09-25 10:00", "auto_send", "hash-r3", now, now))
            conn.commit()
        finally:
            conn.close()
        self.histories["8613900000000"] = {"messages": [
            {"direction": "inbound", "messageKey": "r3", "timestamp": "2026-09-22 12:00:00",
             "type": "text", "text": "Thanks, received."},
        ]}

        result = W.import_inbound("8613900000000")
        self.assertEqual(result["tasksClosed"], 0)
        self.assertEqual(result["blockedRunningTasks"], ["TSK-R3"])
        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-R3'").fetchone()["status"], "open")
            notice = conn.execute("SELECT kind,severity,is_resolved FROM crm_notifications WHERE customer_id='CUS-R3'").fetchone()
            self.assertEqual(notice["kind"], "reply_running_followup")
            self.assertEqual(notice["severity"], "warning")
            self.assertEqual(notice["is_resolved"], 0)
        finally:
            conn.close()

    def test_customer_reply_auto_cancels_scheduled_whatsapp_no_reply_followup(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-ACW1", "Auto Cancel WA", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-ACW1", "CUS-ACW1", "Buyer", whatsapp="+8613800001001")
        conn=db.get_conn()
        original=IRT.WSC.cancel_task
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ACW0","CUS-ACW1","whatsapp","out","跟进","2026-09-24 10:00:00","sent","test","src-acw0",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ACW1","CUS-ACW1","whatsapp","in","客户回复","2026-09-24 11:00:00","Interested","test","src-acw1",now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-ACW1","CUS-ACW1","EVT-ACW0","若无回复，继续 WhatsApp 跟进","2026-09-25 10:00","2026-09-24 10:01:00","2026-09-24 10:01:00"))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,
                 content_hash,approved_content_hash,bridge_task_id,extension_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ACW1","CUS-ACW1","CON-ACW1","TSK-ACW1","Buyer","8613800001001","follow up","2026-09-25 10:00",
                 "auto_send","scheduled","approved","hash-acw1","hash-acw1","BR-ACW1","pending",now,now))
            calls=[]
            IRT.WSC.cancel_task=lambda **kw: calls.append(kw) or {"ok":True,"state":"cancelled","id":"BR-ACW1"}
            result=IRT.close_stale_no_reply_tasks(conn,"CUS-ACW1",reply_event_id="EVT-ACW1",reply_at_bj="2026-09-24 11:00:00")
            conn.commit()
            self.assertEqual(result["closed"],["TSK-ACW1"])
            self.assertEqual(result["blockedRunning"],[])
            self.assertEqual(len(calls),1)
            task=conn.execute("SELECT status FROM tasks WHERE id='TSK-ACW1'").fetchone()
            outbox=conn.execute("SELECT status,approval_status,needs_attention FROM whatsapp_outbox WHERE id='WAO-ACW1'").fetchone()
            self.assertEqual(task["status"],"done")
            self.assertEqual(outbox["status"],"cancelled")
            self.assertEqual(outbox["approval_status"],"revoked")
            self.assertEqual(outbox["needs_attention"],0)
        finally:
            IRT.WSC.cancel_task=original
            conn.close()

    def test_customer_reply_waits_for_extension_cancel_then_closes_no_reply_followup(self):
        import inbound_reply_task_service as IRT
        import whatsapp_result_sync as WRS

        self._customer("CUS-ACW2", "Async Cancel WA", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-ACW2", "CUS-ACW2", "Buyer", whatsapp="+8613800001002")
        conn=db.get_conn()
        original_cancel=IRT.WSC.cancel_task
        original_remote=WRS.WSC.task_by_external
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ACW20","CUS-ACW2","whatsapp","out","跟进","2026-09-24 10:00:00","sent","test","src-acw20",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ACW21","CUS-ACW2","whatsapp","in","客户回复","2026-09-24 11:00:00","Please quote","test","src-acw21",now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-ACW2","CUS-ACW2","EVT-ACW20","若无回复，继续 WhatsApp 跟进","2026-09-25 10:00","2026-09-24 10:01:00","2026-09-24 10:01:00"))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,
                 content_hash,approved_content_hash,bridge_task_id,extension_task_id,extension_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ACW2","CUS-ACW2","CON-ACW2","TSK-ACW2","Buyer","8613800001002","follow up","2026-09-25 10:00",
                 "auto_send","scheduled","approved","hash-acw2","hash-acw2","BR-ACW2","EXT-ACW2","pending",now,now))
            conn.commit()
            IRT.WSC.cancel_task=lambda **kw:{"ok":True,"state":"cancel_requested","id":"BR-ACW2","extensionTaskId":"EXT-ACW2"}
            first=IRT.close_stale_no_reply_tasks(conn,"CUS-ACW2",reply_event_id="EVT-ACW21",reply_at_bj="2026-09-24 11:00:00")
            conn.commit()
            self.assertEqual(first["closed"],[])
            self.assertEqual(first["blockedRunning"],["TSK-ACW2"])
            row=conn.execute("SELECT status,needs_attention FROM whatsapp_outbox WHERE id='WAO-ACW2'").fetchone()
            self.assertEqual(row["status"],"scheduled")
            self.assertEqual(row["needs_attention"],1)
            WRS.WSC.task_by_external=lambda external_id:{
                "id":"BR-ACW2","external_id":external_id,"state":"cancelled",
                "extension_task_id":"EXT-ACW2","extension_status":"cancelled","error":None,
            }
        finally:
            IRT.WSC.cancel_task=original_cancel
            conn.close()
        try:
            synced=WRS.sync_one("WAO-ACW2")
            self.assertEqual(synced["status"],"cancelled")
            self.assertTrue(synced["invalidated_followup_task_closed"])
            conn=db.get_conn()
            task=conn.execute("SELECT status FROM tasks WHERE id='TSK-ACW2'").fetchone()
            self.assertEqual(task["status"],"done")
            open_notice=conn.execute("SELECT COUNT(*) FROM crm_notifications WHERE dedupe_key LIKE 'reply-running-followup:TSK-ACW2:%' AND is_resolved=0").fetchone()[0]
            self.assertEqual(open_notice,0)
            conn.close()
        finally:
            WRS.WSC.task_by_external=original_remote

    def test_customer_reply_auto_cancels_scheduled_email_no_reply_followup(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-ACE1", "Auto Cancel Email", status="已发邮件", tz="Asia/Shanghai")
        conn=db.get_conn()
        original=IRT.EMC.cancel
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ACE0","CUS-ACE1","email","out","跟进","2026-09-24 10:00:00","sent","test","src-ace0",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ACE1","CUS-ACE1","email","in","客户回复","2026-09-24 11:00:00","Thanks","test","src-ace1",now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-ACE1","CUS-ACE1","EVT-ACE0","若无回复，继续 Email 跟进","2026-09-25 10:00","2026-09-24 10:01:00","2026-09-24 10:01:00"))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,task_id,to_addr,subject,body_text,send_at_beijing,status,approval_status,
                 content_hash,approved_content_hash,email_mcp_msgid,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ACE1","CUS-ACE1","TSK-ACE1","buyer@example.com","Follow-up","follow up","2026-09-25 10:00",
                 "scheduled","approved","hash-ace1","hash-ace1","MCP-ACE1",now,now))
            calls=[]
            IRT.EMC.cancel=lambda msgid: calls.append(msgid) or {"ok":True,"status":"cancelled","msgid":msgid}
            result=IRT.close_stale_no_reply_tasks(conn,"CUS-ACE1",reply_event_id="EVT-ACE1",reply_at_bj="2026-09-24 11:00:00")
            conn.commit()
            self.assertEqual(result["closed"],["TSK-ACE1"])
            self.assertEqual(calls,["MCP-ACE1"])
            outbox=conn.execute("SELECT status,approval_status,needs_attention FROM email_outbox WHERE id='EML-ACE1'").fetchone()
            self.assertEqual(outbox["status"],"cancelled")
            self.assertEqual(outbox["approval_status"],"revoked")
            self.assertEqual(outbox["needs_attention"],0)
        finally:
            IRT.EMC.cancel=original
            conn.close()

    def test_startup_reconcile_closes_preexisting_invalidated_no_reply_task(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-RNF1", "Reconcile No Reply", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RNF0","CUS-RNF1","email","out","跟进","2026-09-24 09:00:00","sent","test","src-rnf0",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RNF1","CUS-RNF1","email","in","客户回复","2026-09-24 10:00:00","reply","test","src-rnf1",now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-RNF1","CUS-RNF1","EVT-RNF0","若无回复，继续跟进","2026-09-25 09:00","2026-09-24 09:01:00","2026-09-24 09:01:00"))
            result=IRT.reconcile_all_invalidated_no_reply_followups(conn)
            conn.commit()
            self.assertEqual(result["closed"],["TSK-RNF1"])
            self.assertEqual(result["blockedRunning"],[])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-RNF1'").fetchone()["status"],"done")
        finally:
            conn.close()

    def test_customer_cadence_no_reply_task_is_closed_after_real_reply(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-RNF2", "Cadence No Reply", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RNF20","CUS-RNF2","email","out","跟进","2026-10-05 17:50:00","sent","test","src-rnf20",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RNF21","CUS-RNF2","email","in","客户回复","2026-10-05 18:55:00","We buy locally","test","src-rnf21",now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,status,is_send,task_type,processing_state,
                 created_at,updated_at)
                VALUES(?,?,?,?, 'follow_up','open',1,'no_reply_followup','idle',?,?)""",
                ("TSK-RNF2","CUS-RNF2","第14-21天跟进：有匹配资料时继续推进","2026-10-12 14:00",
                 "2026-10-05 17:56:46","2026-10-05 17:56:46"))
            result=IRT.close_stale_no_reply_tasks(
                conn,"CUS-RNF2",reply_event_id="EVT-RNF21",reply_at_bj="2026-10-05 18:55:00")
            conn.commit()
            self.assertEqual(result["closed"],["TSK-RNF2"])
            task=conn.execute("SELECT status FROM tasks WHERE id='TSK-RNF2'").fetchone()
            self.assertEqual(task["status"],"done")
        finally:
            conn.close()

    def test_startup_reconcile_creates_missing_reply_review_from_existing_event(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-RRV1", "Repair Reply Review", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RRV1","CUS-RRV1","whatsapp","in","客户回复","2026-09-24 18:00:00","Please send TDS","test","src-rrv1",now))
            result=IRT.reconcile_all_reply_review_tasks(conn)
            conn.commit()
            self.assertEqual(len(result["created"]),1)
            task=conn.execute("SELECT * FROM tasks WHERE customer_id='CUS-RRV1' AND status='open' AND note LIKE '【客户新回复待处理】%'").fetchone()
            self.assertIsNotNone(task)
            self.assertEqual(task["event_id"],"EVT-RRV1")
            self.assertEqual(task["is_send"],0)
            self.assertEqual(task["task_type"],"reply_review")
            self.assertEqual(task["rule_version"],"task-rule-v1")
            self.assertEqual(task["trigger_type"],"inbound_reply")
            self.assertEqual(task["source_event_id"],"EVT-RRV1")
            self.assertEqual(task["auto_policy"],"analyze_reply")
        finally:
            conn.close()

    def test_startup_reply_review_reconcile_does_not_reopen_handled_reply(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-RRV2", "Handled Existing Reply", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RRV20","CUS-RRV2","email","in","客户回复","2026-09-24 18:00:00","Need COA","test","src-rrv20",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RRV21","CUS-RRV2","email","out","跟进","2026-09-24 18:30:00","COA sent","test","src-rrv21",now))
            result=IRT.reconcile_all_reply_review_tasks(conn)
            conn.commit()
            self.assertEqual(result["created"],[])
            self.assertIn("EVT-RRV20",result["handled"])
            count=conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-RRV2' AND status='open' AND note LIKE '【客户新回复待处理】%'").fetchone()[0]
            self.assertEqual(count,0)
        finally:
            conn.close()

    def test_startup_reply_review_reconcile_keeps_ack_timeline_only(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-RRV3", "Ack Existing Reply", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RRV3","CUS-RRV3","whatsapp","in","客户回复","2026-09-24 18:00:00","Thanks","test","src-rrv3",now))
            result=IRT.reconcile_all_reply_review_tasks(conn)
            conn.commit()
            self.assertIn("EVT-RRV3",result["acknowledgementOnly"])
            count=conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-RRV3' AND status='open' AND note LIKE '【客户新回复待处理】%'").fetchone()[0]
            self.assertEqual(count,0)
        finally:
            conn.close()

    def test_completed_send_does_not_create_no_reply_branch_if_customer_already_replied(self):
        import task_completion_service as TCS

        self._customer("CUS-NRB1", "No Reply Branch Guard", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,status,kind,priority,note,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("TSK-NRB1","CUS-NRB1","send follow-up","2026-09-24 10:00","open","action","A",
                 "【无回复后续分支】\n下一节点：2026-10-01 10:00 北京时间 | email\n动作：轻推一次",
                 1,now,now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-NRB1","CUS-NRB1","email","in","客户回复","2026-09-24 11:00:00","Please send TDS","test","src-nrb1",now))
            result=TCS.complete_send_task(
                conn,"TSK-NRB1",create_event=True,sent_at="2026-09-24 10:00:00",
                channel="email",body="our earlier message",actor="system",
            )
            conn.commit()
            self.assertIsNone(result["next_task_id"])
            count=conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-NRB1' AND status='open' AND kind='follow_up'").fetchone()[0]
            self.assertEqual(count,0)
        finally:
            conn.close()

    def test_completed_send_still_creates_no_reply_branch_when_no_customer_reply(self):
        import task_completion_service as TCS

        self._customer("CUS-NRB2", "No Reply Branch Normal", status="已联系", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,status,kind,priority,note,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("TSK-NRB2","CUS-NRB2","send follow-up","2026-09-24 10:00","open","action","A",
                 "【无回复后续分支】\n下一节点：2026-10-01 10:00 北京时间 | email\n动作：轻推一次",
                 1,now,now))
            result=TCS.complete_send_task(
                conn,"TSK-NRB2",create_event=True,sent_at="2026-09-24 10:00:00",
                channel="email",body="our earlier message",actor="system",
            )
            conn.commit()
            self.assertIsNotNone(result["next_task_id"])
            task=conn.execute("SELECT * FROM tasks WHERE id=?",(result["next_task_id"],)).fetchone()
            self.assertEqual(task["kind"],"follow_up")
            self.assertEqual(task["status"],"open")
            self.assertEqual(task["task_type"],"no_reply_followup")
            self.assertEqual(task["rule_version"],"task-rule-v1")
            self.assertEqual(task["trigger_type"],"no_reply_at")
            self.assertEqual(task["source_task_id"],"TSK-NRB2")
            self.assertEqual(task["auto_policy"],"prepare_followup")
        finally:
            conn.close()

    def test_completed_send_creates_waiting_branch_when_next_step_is_internal_check(self):
        import task_completion_service as TCS
        import queries as Q

        self._customer("CUS-NRB3", "No Reply Internal Check", status="已联系", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,status,kind,priority,note,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("TSK-NRB3","CUS-NRB3","send follow-up","2026-09-24 10:00","open","action","A",
                 "【无回复后续分支】\n下一节点：2026-10-01 10:00 北京时间\n动作：内部复核是否有客户回复，无回复则暂停",
                 1,now,now))
            result=TCS.complete_send_task(
                conn,"TSK-NRB3",create_event=True,sent_at="2026-09-24 10:00:00",
                channel="email",body="our earlier message",actor="system",
            )
            conn.commit()
            self.assertIsNotNone(result["next_task_id"])
            task=conn.execute("SELECT * FROM tasks WHERE id=?",(result["next_task_id"],)).fetchone()
            self.assertEqual(task["kind"],"waiting")
            self.assertEqual(task["is_send"],0)
            self.assertEqual(task["task_type"],"internal_review")
            self.assertEqual(task["rule_version"],"task-rule-v1")
            self.assertEqual(task["trigger_type"],"no_reply_at")
            self.assertEqual(task["auto_policy"],"human_review")
            self.assertEqual(task["requires_approval"],0)
            wb=Q.workbench(conn,today="2026-10-01")
            main_ids={x["id"] for name in ("reply_pending","overdue","due_today","soon","undated","ready") for x in wb[name]}
            self.assertNotIn(task["id"],main_ids)
            self.assertIn(task["id"],{x["id"] for x in wb["waiting"]})
        finally:
            conn.close()

    def test_completed_send_with_explicit_terminal_policy_creates_low_frequency_waiting_review(self):
        import task_completion_service as TCS

        self._customer("CUS-NRB4", "No Reply Low Frequency", status="已联系", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,status,kind,priority,note,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("TSK-NRB4","CUS-NRB4",
                 "若无回复，2026-09-30 10:00 后续跟进：如无回复，仅做一次简短转介确认；再无回应则降低频率并评估官网询价邮箱",
                 "2026-09-30 10:00","open","follow_up","A",
                 "【系统自动生成】\n【后续分支】\n下一节点：2026-09-30 10:00 北京时间 | email\n"
                 "动作：如无回复，仅做一次简短转介确认；再无回应则降低频率并评估官网询价邮箱。",
                 1,now,now))
            result=TCS.complete_send_task(
                conn,"TSK-NRB4",create_event=True,sent_at="2026-09-30 10:00:00",
                channel="email",body="short referral follow-up",actor="system",
            )
            conn.commit()
            self.assertIsNotNone(result["next_task_id"])
            source=conn.execute("SELECT * FROM tasks WHERE id='TSK-NRB4'").fetchone()
            self.assertEqual(source["status"],"done")
            self.assertEqual(source["processing_state"],"done")
            task=conn.execute("SELECT * FROM tasks WHERE id=?",(result["next_task_id"],)).fetchone()
            self.assertEqual(task["kind"],"waiting")
            self.assertEqual(task["is_send"],0)
            self.assertEqual(task["priority"],"C")
            self.assertEqual(task["status"],"open")
            self.assertEqual(task["due_date"],"2026-10-30 10:00")
            self.assertIn("低频复核",task["action"])
            self.assertIn("不创建高频外发",task["note"])
        finally:
            conn.close()

    def test_completed_send_without_future_time_or_terminal_policy_creates_no_successor(self):
        import task_completion_service as TCS

        self._customer("CUS-NRB5", "No Invented Successor", status="已联系", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,status,kind,priority,note,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("TSK-NRB5","CUS-NRB5","发送一次资料确认","2026-09-30 10:00","open","action","A",
                 "仅完成本次发送；没有约定后续日期，也没有降频或暂停策略。",1,now,now))
            result=TCS.complete_send_task(
                conn,"TSK-NRB5",create_event=True,sent_at="2026-09-30 10:00:00",
                channel="email",body="one message",actor="system",
            )
            conn.commit()
            self.assertIsNone(result["next_task_id"])
            count=conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-NRB5' AND status='open'"
            ).fetchone()[0]
            self.assertEqual(count,0)
        finally:
            conn.close()

    def test_workbench_hides_task_with_active_whatsapp_outbox(self):
        import queries as Q

        self._customer("CUS-W1", "Workbench WA", status="已发WhatsApp")
        self._contact("CON-W1", "CUS-W1", "Buyer", whatsapp="+8613700000000")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'open',1,?,?)""",
                ("TSK-W1", "CUS-W1", "WhatsApp follow-up", "2026-09-24 15:00", "follow_up", now, now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?)""",
                ("WAO-W1", "CUS-W1", "CON-W1", "TSK-W1", "Buyer", "+8613700000000", "follow up",
                 "2026-09-24 15:00", "auto_send", "hash-w1", now, now))
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-24")
            visible = {x["id"] for bucket in ("overdue", "due_today", "soon", "undated") for x in wb[bucket]}
            self.assertNotIn("TSK-W1", visible)
        finally:
            conn.close()

    def test_whatsapp_link_validation_rejects_closed_task(self):
        from fastapi import HTTPException
        import router_whatsapp as RW

        self._customer("CUS-G1", "Gate Test")
        self._contact("CON-G1", "CUS-G1", "Buyer", whatsapp="+8613600000000")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,kind,status,created_at,updated_at,done_at)
                VALUES(?,?,?,'follow_up','done',?,?,?)""",
                ("TSK-G1", "CUS-G1", "old follow-up", now, now, now))
            conn.commit()
            with self.assertRaises(HTTPException) as ctx:
                RW._validate_links(conn, "CUS-G1", "CON-G1", "TSK-G1")
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            conn.close()

    def test_unknown_timezone_does_not_fake_beijing_touch_or_close_task(self):
        self._customer("CUS-Z1", "Unknown TZ", status="已发WhatsApp", tz=None,
                       first="2026-09-01 09:00:00", last="2026-09-14 12:00:00")
        self._contact("CON-Z1", "CUS-Z1", "Buyer", whatsapp="+8613500000000")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-Z0", "CUS-Z1", "whatsapp", "out", "跟进", "2026-09-20 10:00:00",
                 "sent", "test", "src-z0", now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-Z1", "CUS-Z1", "EVT-Z0", "若无回复，2026-09-25 10:00 后续跟进：安静收尾",
                 "2026-09-25 10:00", "2026-09-20 10:01:00", "2026-09-20 10:01:00"))
            conn.commit()
        finally:
            conn.close()
        self.histories["8613500000000"] = {"messages": [
            {"direction": "inbound", "messageKey": "z1", "timestamp": "2026-09-22 12:00:00",
             "type": "text", "text": "Hello"},
        ]}

        result = W.import_inbound("8613500000000")
        self.assertEqual(result["statusAdvanced"], 1)
        self.assertEqual(result["touchUpdated"], 0)
        self.assertEqual(result["tasksClosed"], 0)
        conn = db.get_conn()
        try:
            customer = conn.execute("SELECT status,last_touch_at FROM customers WHERE id='CUS-Z1'").fetchone()
            event = conn.execute("SELECT occurred_at_bj,occurred_at_local FROM events WHERE message_id='z1'").fetchone()
            task = conn.execute("SELECT status FROM tasks WHERE id='TSK-Z1'").fetchone()
            self.assertEqual(customer["status"], "已回复")
            self.assertEqual(customer["last_touch_at"], "2026-09-14 12:00:00")
            self.assertIsNone(event["occurred_at_bj"])
            self.assertEqual(event["occurred_at_local"], "2026-09-22 12:00:00")
            self.assertEqual(task["status"], "open")
        finally:
            conn.close()

    def test_internal_luoke_sender_never_matches_customer_or_thread(self):
        import email_reply_service as ERS

        self._customer("CUS-INTERNAL", "Internal Sender Trap", status="已发邮件", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                "INSERT INTO contacts(id,customer_id,name,email) VALUES(?,?,?,?)",
                ("CON-INTERNAL", "CUS-INTERNAL", "Iris", "irissun@luokechem.com"),
            )
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,to_addr,subject,body_text,status,approval_status,smtp_message_id,sent_at,created_at,updated_at
                   ) VALUES('EML-INTERNAL','CUS-INTERNAL','irissun@luokechem.com','Internal chain','test','sent','approved',
                            '<internal-chain@luokechem.com>','2026-09-20 09:00:00',?,?)""",
                (now, now),
            )
            conn.commit()
            result = ERS.ingest_reply(conn, {
                "folder": "INBOX", "imap_uidvalidity": "1", "uid": "internal-1",
                "message_id": "<internal-reply@luokechem.com>",
                "in_reply_to": "<internal-chain@luokechem.com>",
                "from_name": "Iris Sun", "from_addr": "irissun@luokechem.com",
                "to": ["alexli@luokechem.com"], "cc": [],
                "subject": "Re: Internal chain", "body_text": "internal test",
                "received_at_bj": "2026-09-22 11:00:00", "kind": "reply",
                "references": [], "attachments": [],
            })
            conn.commit()
            self.assertEqual(result["match_status"], "unmatched")
            self.assertEqual(result["match_method"], "internal_sender")
            self.assertIsNone(result["customer_id"])
            self.assertIsNone(result["event_id"])
            self.assertFalse(result["reply_task_created"])
            inbound = conn.execute("SELECT customer_id,contact_id,event_id,match_status,match_method FROM email_inbound WHERE id=?", (result["id"],)).fetchone()
            self.assertIsNone(inbound["customer_id"])
            self.assertIsNone(inbound["contact_id"])
            self.assertIsNone(inbound["event_id"])
            self.assertEqual(inbound["match_status"], "unmatched")
            self.assertEqual(inbound["match_method"], "internal_sender")
            self.assertEqual(conn.execute("SELECT status FROM customers WHERE id='CUS-INTERNAL'").fetchone()["status"], "已发邮件")
        finally:
            conn.close()

    def test_email_real_reply_uses_same_no_reply_task_closure(self):
        import email_reply_service as ERS

        self._customer("CUS-E1", "Email Reply Test", status="已发邮件", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("INSERT INTO contacts(id,customer_id,name,email) VALUES(?,?,?,?)",
                         ("CON-E1", "CUS-E1", "Buyer", "buyer@example.com"))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-E0", "CUS-E1", "email", "out", "跟进", "2026-09-20 09:00:00",
                 "sent", "test", "src-e0", now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'follow_up','open',1,?,?)""",
                ("TSK-E1", "CUS-E1", "EVT-E0", "若无回复，2026-09-25 09:00 后续跟进：短邮件",
                 "2026-09-25 09:00", "2026-09-20 09:01:00", "2026-09-20 09:01:00"))
            conn.commit()
            result = ERS.ingest_reply(conn, {
                "folder": "INBOX", "imap_uidvalidity": "1", "uid": "101",
                "message_id": "<reply-e1@example.com>", "from_name": "Buyer",
                "from_addr": "buyer@example.com", "to": ["irissun@luokechem.com"], "cc": [],
                "subject": "Re: Polymer additives", "body_text": "Please send TDS.",
                "received_at_bj": "2026-09-22 11:00:00", "kind": "reply",
                "references": [], "attachments": [],
            })
            conn.commit()
            self.assertEqual(result["match_status"], "applied")
            self.assertEqual(result["tasks_closed"], ["TSK-E1"])
            self.assertTrue(result["reply_task_created"])
            self.assertTrue(result["reply_task_id"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-E1'").fetchone()["status"], "done")
            import queries as Q
            wb = Q.workbench(conn, today="2026-09-22")
            self.assertEqual([x["id"] for x in wb["reply_pending"]], [result["reply_task_id"]])
            duplicate_buckets = {x["id"] for name in ("overdue", "due_today", "soon", "undated", "ready") for x in wb[name]}
            self.assertNotIn(result["reply_task_id"], duplicate_buckets)
        finally:
            conn.close()

    def test_multiple_whatsapp_messages_coalesce_one_reply_review_task(self):
        self._customer("CUS-C1", "Coalesce Replies", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-C1", "CUS-C1", "Buyer", whatsapp="+8613411111111")
        self.histories["8613411111111"] = {"messages": [
            {"direction": "inbound", "messageKey": "c1", "timestamp": "2026-09-24 10:00:00",
             "type": "text", "text": "Hello"},
            {"direction": "inbound", "messageKey": "c2", "timestamp": "2026-09-24 10:01:00",
             "type": "text", "text": "Can you send COA?"},
        ]}
        result = W.import_inbound("8613411111111")
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["replyTasksCreated"], 1)
        self.assertEqual(len(result["replyTaskIds"]), 1)
        conn = db.get_conn()
        try:
            rows = conn.execute("SELECT * FROM tasks WHERE customer_id='CUS-C1' AND note LIKE '【客户新回复待处理】%'").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertIn("Can you send COA?", rows[0]["action"])
            newest_event = conn.execute("SELECT id FROM events WHERE message_id='c2'").fetchone()["id"]
            self.assertEqual(rows[0]["event_id"], newest_event)
        finally:
            conn.close()

    def test_reply_review_auto_closes_after_later_outbound(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-H1", "Handled Reply", status="已回复", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-HIN", "CUS-H1", "email", "in", "客户回复", "2026-09-24 10:00:00",
                 "Please send TDS", "test", "src-hin", now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-H1", reply_event_id="EVT-HIN", channel="email",
                body="Please send TDS", reply_at_bj="2026-09-24 10:00:00",
            )
            self.assertTrue(review["created"])
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-HOUT", "CUS-H1", "whatsapp", "out", "跟进", "2026-09-24 10:30:00",
                 "Sent TDS", "test", "src-hout", now))
            closed = IRT.close_reply_review_tasks_after_outbound(
                conn, "CUS-H1", outbound_event_id="EVT-HOUT", outbound_at_bj="2026-09-24 10:30:00",
            )
            self.assertEqual(closed["closed"], [review["id"]])
            task = conn.execute("SELECT status,done_at FROM tasks WHERE id=?", (review["id"],)).fetchone()
            self.assertEqual(task["status"], "done")
            self.assertTrue(task["done_at"])
        finally:
            conn.close()

    def test_late_import_reply_does_not_reopen_if_later_outbound_exists(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-H2", "Late Imported Reply", status="已回复", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-LIN", "CUS-H2", "whatsapp", "in", "客户回复", "2026-09-20 09:00:00",
                 "Can you quote?", "test", "src-lin", now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-LOUT", "CUS-H2", "email", "out", "报价", "2026-09-20 11:00:00",
                 "Quotation sent", "test", "src-lout", now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-H2", reply_event_id="EVT-LIN", channel="whatsapp",
                body="Can you quote?", reply_at_bj="2026-09-20 09:00:00",
            )
            self.assertFalse(review["created"])
            self.assertTrue(review["handledByOutbound"])
            self.assertEqual(review["outboundEventId"], "EVT-LOUT")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-H2' AND status='open'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_acknowledgement_only_reply_does_not_create_review_task(self):
        self._customer("CUS-ACK1", "Ack Only", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-ACK1", "CUS-ACK1", "Buyer", whatsapp="+8613311111111")
        self.histories["8613311111111"] = {"messages": [
            {"direction": "inbound", "messageKey": "ack1", "timestamp": "2026-09-24 12:00:00",
             "type": "text", "text": "OK THANK U S"},
        ]}
        result = W.import_inbound("8613311111111")
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["replyTasksCreated"], 0)
        self.assertEqual(result["replyTasksSkippedAck"], 1)
        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-ACK1'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE customer_id='CUS-ACK1' AND event_type='客户回复'").fetchone()[0], 1)
        finally:
            conn.close()

    def test_ack_with_business_request_still_creates_review_task(self):
        self._customer("CUS-ACK2", "Ack Plus Request", status="已发WhatsApp", tz="Asia/Shanghai")
        self._contact("CON-ACK2", "CUS-ACK2", "Buyer", whatsapp="+8613211111111")
        self.histories["8613211111111"] = {"messages": [
            {"direction": "inbound", "messageKey": "ack2", "timestamp": "2026-09-24 12:05:00",
             "type": "text", "text": "Thanks, please send TDS"},
        ]}
        result = W.import_inbound("8613211111111")
        self.assertEqual(result["replyTasksCreated"], 1)
        self.assertEqual(result["replyTasksSkippedAck"], 0)

    def test_email_acknowledgement_only_reply_skips_review_task(self):
        import email_reply_service as ERS

        self._customer("CUS-EACK", "Email Ack", status="已发邮件", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            conn.execute("INSERT INTO contacts(id,customer_id,name,email) VALUES(?,?,?,?)",
                         ("CON-EACK", "CUS-EACK", "Buyer", "ack@example.com"))
            result = ERS.ingest_reply(conn, {
                "folder": "INBOX", "imap_uidvalidity": "1", "uid": "201",
                "message_id": "<ack-201@example.com>", "from_name": "Buyer",
                "from_addr": "ack@example.com", "to": ["irissun@luokechem.com"], "cc": [],
                "subject": "Re: Additives", "body_text": "Noted",
                "received_at_bj": "2026-09-24 12:10:00", "kind": "reply",
                "references": [], "attachments": [],
            })
            conn.commit()
            self.assertEqual(result["match_status"], "applied")
            self.assertTrue(result["reply_task_ack_only"])
            self.assertIsNone(result["reply_task_id"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-EACK'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_ilhan_style_reply_then_gmail_reaction_does_not_reopen_followup(self):
        import email_reply_service as ERS
        import inbound_reply_task_service as IRT

        self._customer("CUS-ILHAN", "İlhan Plastik", status="已发邮件", tz="Europe/Istanbul")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("INSERT INTO contacts(id,customer_id,name,email) VALUES(?,?,?,?)",
                         ("CON-ILHAN", "CUS-ILHAN", "Mohammed", "export2@ilhanplastik.com.tr"))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,status,is_send,task_type,trigger_type,
                 auto_policy,created_at,updated_at)
                VALUES(?,?,?,?,?,'open',1,'no_reply_followup','no_reply_at','prepare_followup',?,?)""",
                ("TSK-ILHAN-CAD", "CUS-ILHAN",
                 "第14-21天跟进：有匹配资料时继续推进", "2026-10-12 14:00", "follow_up",
                 "2026-10-05 17:56:46", "2026-10-05 17:56:46"))
            conn.commit()

            first = ERS.ingest_reply(conn, {
                "folder": "INBOX", "imap_uidvalidity": "1", "uid": "202",
                "message_id": "<ilhan-local@example.com>", "from_name": "Mohammed",
                "from_addr": "export2@ilhanplastik.com.tr", "to": ["alexli@luokechem.com"], "cc": [],
                "subject": "Re: Polymer additives for İlhan masterbatch applications",
                "body_text": "Hello Mr. Alex, Actually we buy our needs from the local market.",
                "received_at_bj": "2026-10-05 18:55:54", "kind": "reply",
                "references": [], "attachments": [],
            })
            self.assertEqual(first["tasks_closed"], ["TSK-ILHAN-CAD"])
            self.assertTrue(first["reply_task_created"])
            review_id = first["reply_task_id"]
            self.assertEqual(
                conn.execute("SELECT status FROM tasks WHERE id='TSK-ILHAN-CAD'").fetchone()["status"],
                "done",
            )

            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ILHAN-OUT", "CUS-ILHAN", "email", "out", "跟进", "2026-10-05 19:15:01",
                 "Thank you for letting me know.", "test", "src-ilhan-out", now))
            closed = IRT.close_reply_review_tasks_after_outbound(
                conn, "CUS-ILHAN", outbound_event_id="EVT-ILHAN-OUT",
                outbound_at_bj="2026-10-05 19:15:01",
            )
            self.assertEqual(closed["closed"], [review_id])

            reaction = ERS.ingest_reply(conn, {
                "folder": "INBOX", "imap_uidvalidity": "1", "uid": "203",
                "message_id": "<ilhan-reaction@example.com>", "from_name": "Mohammed",
                "from_addr": "export2@ilhanplastik.com.tr", "to": ["alexli@luokechem.com"], "cc": [],
                "subject": "Re: Polymer additives for İlhan masterbatch applications",
                "body_text": (
                    "👍 Mohammed Shnewra, Gmail "
                    "<https://www.google.com/gmail/about/?utm_campaign=emojireactionemail> aracılığıyla tepki verdi "
                    "> Dear Mohammed, Thank you for letting me know. If you consider sourcing from China in the future, please contact me."
                ),
                "received_at_bj": "2026-10-05 19:16:16", "kind": "reply",
                "references": [], "attachments": [],
            })
            conn.commit()
            self.assertTrue(reaction["reply_task_ack_only"])
            self.assertIsNone(reaction["reply_task_id"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id=?", (review_id,)).fetchone()["status"], "done")
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-ILHAN-CAD'").fetchone()["status"], "done")
            open_reviews = conn.execute("""SELECT COUNT(*) FROM tasks
                WHERE customer_id='CUS-ILHAN' AND status='open' AND task_type='reply_review'""").fetchone()[0]
            self.assertEqual(open_reviews, 0)
        finally:
            conn.close()

    def test_reconcile_closes_legacy_review_task_for_gmail_reaction(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-REACTION-REPAIR", "Reaction Repair", status="已回复", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            body = (
                "👍 Buyer, Gmail "
                "<https://www.google.com/gmail/about/?utm_campaign=emojireactionemail> reacted "
                "> Please send quotation and COA"
            )
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-REACTION-REPAIR", "CUS-REACTION-REPAIR", "email", "in", "客户回复",
                 "2026-10-05 19:16:16", "Re: Additives", body, "test", "reaction-repair", now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,event_id,action,due_date,status,kind,is_send,task_type,note,created_at,updated_at)
                VALUES(?,?,?,?,?,'open','action',0,'reply_review',?,?,?)""",
                ("TSK-REACTION-REPAIR", "CUS-REACTION-REPAIR", "EVT-REACTION-REPAIR",
                 "处理客户新回复（Email）：Re: Additives", "2026-10-05 19:17:00",
                 "【客户新回复待处理】\n最新回复事件：EVT-REACTION-REPAIR", now, now))
            out = IRT.reconcile_all_reply_review_tasks(conn)
            conn.commit()
            self.assertIn("EVT-REACTION-REPAIR", out["acknowledgementOnly"])
            self.assertIn("TSK-REACTION-REPAIR", out["closed"])
            self.assertEqual(
                conn.execute("SELECT status FROM tasks WHERE id='TSK-REACTION-REPAIR'").fetchone()["status"],
                "done",
            )
        finally:
            conn.close()

    def test_email_reply_missing_received_timestamp_still_closes_no_reply_cadence(self):
        import email_reply_service as ERS

        self._customer("CUS-E-NOTS", "Email No Timestamp", status="已发邮件", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            conn.execute("INSERT INTO contacts(id,customer_id,name,email) VALUES(?,?,?,?)",
                         ("CON-E-NOTS", "CUS-E-NOTS", "Buyer", "nots@example.com"))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,status,is_send,task_type,created_at,updated_at)
                VALUES(?,?,?,?,?,'open',1,'no_reply_followup',?,?)""",
                ("TSK-E-NOTS", "CUS-E-NOTS", "第14-21天跟进", "2099-01-01 09:00", "follow_up",
                 "2000-01-01 09:00:00", "2000-01-01 09:00:00"))
            result = ERS.ingest_reply(conn, {
                "folder": "INBOX", "imap_uidvalidity": "1", "uid": "204",
                "message_id": "<no-ts-1@example.com>", "from_name": "Buyer",
                "from_addr": "nots@example.com", "to": ["alexli@luokechem.com"], "cc": [],
                "subject": "Re: Additives", "body_text": "We source locally for now.",
                "kind": "reply", "references": [], "attachments": [],
            })
            conn.commit()
            self.assertEqual(result["tasks_closed"], ["TSK-E-NOTS"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-E-NOTS'").fetchone()["status"], "done")
            self.assertTrue(result["reply_task_created"])
        finally:
            conn.close()

    def test_late_import_reply_respects_existing_post_reply_work_task(self):
        import inbound_reply_task_service as IRT

        self._customer("CUS-H3", "Already Handled By Task", status="已回复", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-TIN", "CUS-H3", "whatsapp", "in", "客户回复", "2026-09-18 15:02:00",
                 "Call confirmed future purchasing plan", "test", "src-tin", now))
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,status,is_send,created_at,updated_at)
                VALUES(?,?,?,?,?,'open',0,?,?)""",
                ("TSK-H3", "CUS-H3", "低频维护：确认是否出现新的采购计划", "2026-10-19 11:30",
                 "action", "2026-09-18 15:04:36", "2026-09-18 15:04:36"))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-H3", reply_event_id="EVT-TIN", channel="whatsapp",
                body="Call confirmed future purchasing plan", reply_at_bj="2026-09-18 15:02:00",
            )
            self.assertFalse(review["created"])
            self.assertTrue(review["handledByExistingTask"])
            self.assertEqual(review["existingTaskId"], "TSK-H3")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE note LIKE '【客户新回复待处理】%'").fetchone()[0], 0)
        finally:
            conn.close()

    def test_manual_event_route_cannot_fake_verified_whatsapp_reply_or_email_send(self):
        import app as APP

        self._customer("CUS-M1", "Manual Event Customer", status="已发WhatsApp", tz="Asia/Shanghai")
        with db.get_conn() as owner_conn:
            owner_conn.execute("""UPDATE customers SET owner_user_id='usr_alex'
                WHERE id='CUS-M1'""")
        inbound = APP.create_event("CUS-M1", APP.EventIn(
            channel="whatsapp", direction="in", event_type="客户回复",
            occurred_at_bj="2026-09-24 13:00:00", body="Please send COA",
        ))
        self.assertTrue(inbound["ok"])
        self.assertFalse(inbound["verified_reply"])
        self.assertFalse(inbound["status_changed"])
        self.assertIsNone(inbound["reply_task"])
        conn = db.get_conn()
        try:
            customer = conn.execute("SELECT status FROM customers WHERE id='CUS-M1'").fetchone()
            review = conn.execute("SELECT id FROM tasks WHERE customer_id='CUS-M1' AND note LIKE '【客户新回复待处理】%'").fetchone()
            self.assertEqual(customer["status"], "已发WhatsApp")
            self.assertIsNone(review)
            ev = conn.execute("SELECT channel,event_type,source FROM events WHERE id=?",
                              (inbound["event_id"],)).fetchone()
            self.assertEqual(tuple(ev),("other","其他",
                               "signed_manual_private:usr_alex:whatsapp"))
        finally:
            conn.close()

        outbound = APP.create_event("CUS-M1", APP.EventIn(
            channel="email", direction="out", event_type="跟进",
            occurred_at_bj="2026-09-24 13:20:00", body="COA sent",
        ))
        self.assertEqual(outbound["closed_reply_review_tasks"], [])
        self.assertFalse(outbound["verified_send"])
        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-M1' AND note LIKE '【客户新回复待处理】%'").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox WHERE customer_id='CUS-M1'").fetchone()[0],0)
        finally:
            conn.close()

    def test_reply_review_context_and_no_reply_resolution(self):
        import app as APP
        import inbound_reply_task_service as IRT

        self._customer("CUS-RV1", "Reply Review Context", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-RV1", "CUS-RV1", "Buyer", whatsapp="+8613111111111")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RV1", "CUS-RV1", "CON-RV1", "whatsapp", "in", "客户回复",
                 "2026-09-24 14:00:00", "Please send TDS", "test", "src-rv1", now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-RV1", reply_event_id="EVT-RV1", channel="whatsapp",
                body="Please send TDS", reply_at_bj="2026-09-24 14:00:00",
            )
            conn.commit()
        finally:
            conn.close()
        ctx = APP.reply_review_context(review["id"])
        self.assertEqual(ctx["reply_event"]["id"], "EVT-RV1")
        self.assertEqual(ctx["task"]["customer_name"], "Reply Review Context")
        self.assertFalse(ctx["capabilities"]["can_generate_email_draft"])
        result = APP.reply_review_no_reply_needed(review["id"])
        self.assertEqual(result["status"], "done")
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT status,done_at FROM tasks WHERE id=?", (review["id"],)).fetchone()
            self.assertEqual(row["status"], "done")
            self.assertTrue(row["done_at"])
        finally:
            conn.close()

    def test_reply_review_create_next_closes_review_and_never_creates_send_task(self):
        import app as APP
        import inbound_reply_task_service as IRT

        self._customer("CUS-RV2", "Reply Review Next", status="已回复", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RV2", "CUS-RV2", "email", "in", "客户回复", "2026-09-24 14:10:00",
                 "Need COA", "test", "src-rv2", now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-RV2", reply_event_id="EVT-RV2", channel="email",
                body="Need COA", reply_at_bj="2026-09-24 14:10:00",
            )
            conn.commit()
        finally:
            conn.close()
        result = APP.reply_review_create_next(review["id"], APP.ReplyReviewNextIn(
            action="准备客户要求的 COA", due_date="2026-09-25 10:00", kind="action", note="核对批次后准备",
        ))
        self.assertTrue(result["created"])
        conn = db.get_conn()
        try:
            review_row = conn.execute("SELECT status FROM tasks WHERE id=?", (review["id"],)).fetchone()
            next_row = conn.execute("SELECT * FROM tasks WHERE id=?", (result["next_task_id"],)).fetchone()
            self.assertEqual(review_row["status"], "done")
            self.assertEqual(next_row["status"], "open")
            self.assertEqual(next_row["is_send"], 0)
            self.assertEqual(next_row["event_id"], "EVT-RV2")
        finally:
            conn.close()

    def test_email_reply_review_context_exposes_ai_draft_capability_only_for_applied_inbound(self):
        import app as APP
        import inbound_reply_task_service as IRT

        self._customer("CUS-RV3", "Reply Review Email", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-RV3", "CUS-RV3", "Buyer", whatsapp=None, phone=None)
        conn = db.get_conn()
        try:
            conn.execute("UPDATE contacts SET email='buyer-rv3@example.com' WHERE id='CON-RV3'")
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RV3", "CUS-RV3", "CON-RV3", "email", "in", "客户回复", "2026-09-24 14:20:00",
                 "Re: additives", "Please quote AO-1010", "test", "src-rv3", now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                 from_name,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-RV3", "INBOX", "1", "301", "<rv3@example.com>", "<rv3@example.com>", "[]",
                 "Buyer", "buyer-rv3@example.com", "[]", "[]", "Re: additives", "Please quote AO-1010", "[]",
                 "2026-09-24 14:20:00", "reply", "applied", "CUS-RV3", "CON-RV3", "EVT-RV3", now, now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-RV3", reply_event_id="EVT-RV3", channel="email",
                subject="Re: additives", body="Please quote AO-1010", reply_at_bj="2026-09-24 14:20:00",
            )
            conn.commit()
        finally:
            conn.close()
        ctx = APP.reply_review_context(review["id"])
        self.assertEqual(ctx["email_inbound"]["id"], "INB-RV3")
        self.assertTrue(ctx["capabilities"]["can_generate_email_draft"])

    def test_reused_email_analysis_can_create_approval_draft_later(self):
        import email_ai_service as EAIS

        self._customer("CUS-AI1", "AI Reuse", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-AI1", "CUS-AI1", "Buyer")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("UPDATE contacts SET email='ai-reuse@example.com' WHERE id='CON-AI1'")
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-AI1", "CUS-AI1", "CON-AI1", "email", "in", "客户回复", "2026-09-24 15:00:00",
                 "Re: TDS", "Please send TDS", "test", "src-ai1", now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                 from_name,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-AI1", "INBOX", "1", "401", "<ai1@example.com>", "<ai1@example.com>", "[]",
                 "Buyer", "ai-reuse@example.com", "[]", "[]", "Re: TDS", "Please send TDS", "[]",
                 "2026-09-24 15:00:00", "reply", "applied", "CUS-AI1", "CON-AI1", "EVT-AI1", now, now))
            _, context = EAIS.build_context(conn, "INB-AI1")
            ihash = EAIS._input_hash(context)
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,
                 requested_products_json,unsupported_products_json,requested_actions_json,questions_json,
                 reply_subject,reply_body,risk_flags_json,created_at,updated_at,analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-AI1", "INB-AI1", "CUS-AI1", "EVT-AI1", "fake", "test", ihash, "analyzed",
                 "[]", "[]", "[]", "[]", "Re: TDS", "Please find the TDS attached.", "[]", now, now, now))
            result = EAIS.analyze_inbound(conn, "INB-AI1", create_draft=True)
            conn.commit()
            self.assertTrue(result["reused"])
            self.assertTrue(result["draft_created_from_reused_analysis"])
            self.assertTrue(result["reply_outbox_id"])
            outbox = conn.execute("SELECT * FROM email_outbox WHERE id=?", (result["reply_outbox_id"],)).fetchone()
            self.assertIn(outbox["status"], {"awaiting_approval", "draft"})
            self.assertEqual(outbox["approval_status"], "awaiting_approval")
            self.assertIsNone(outbox["task_id"])
        finally:
            conn.close()

    def test_manual_ai_review_draft_allows_refusal_only_and_preserves_thread(self):
        import email_ai_service as EAIS

        self._customer("CUS-AIM1", "AI Manual", status="已回复", tz="Europe/Rome")
        self._contact("CON-AIM1", "CUS-AIM1", "Buyer")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("UPDATE contacts SET email='manual@example.com' WHERE id='CON-AIM1'")
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-AIM1", "CUS-AIM1", "CON-AIM1", "email", "in", "客户回复", "2026-09-25 21:26:00",
                 "Re: additives", "We do not use these products now.", "test", "src-aim1", now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                 from_name,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-AIM1", "INBOX", "1", "501", "<aim1@example.com>", "<aim1@example.com>", '["<older@example.com>"]',
                 "Buyer", "manual@example.com", "[]", "[]", "Re: additives", "We do not use these products now.", "[]",
                 "2026-09-25 21:26:00", "reply", "applied", "CUS-AIM1", "CON-AIM1", "EVT-AIM1", now, now))
            _, context = EAIS.build_context(conn, "INB-AIM1")
            ihash = EAIS._input_hash(context)
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,
                 requested_products_json,unsupported_products_json,requested_actions_json,questions_json,
                 reply_subject,reply_body,risk_flags_json,created_at,updated_at,analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-AIM1", "INB-AIM1", "CUS-AIM1", "EVT-AIM1", "fake", "test", ihash, "needs_review",
                 "[]", "[]", "[]", "[]", "Re: additives", "Thank you for letting us know. We will keep in touch.",
                 '["customer_refusal_no_auto_draft"]', now, now, now))
            result = EAIS.create_manual_review_draft(conn, "INB-AIM1", actor="web")
            conn.commit()
            self.assertTrue(result["manual_review_draft_created"])
            outbox = conn.execute("SELECT * FROM email_outbox WHERE id=?", (result["reply_outbox_id"],)).fetchone()
            self.assertEqual(outbox["status"], "awaiting_approval")
            self.assertEqual(outbox["approval_status"], "awaiting_approval")
            self.assertEqual(outbox["reply_to_inbound_id"], "INB-AIM1")
            self.assertEqual(outbox["in_reply_to"], "<aim1@example.com>")
            self.assertIn("<older@example.com>", outbox["references_json"])
            self.assertIn("<aim1@example.com>", outbox["references_json"])
            again = EAIS.create_manual_review_draft(conn, "INB-AIM1", actor="web")
            self.assertTrue(again["manual_review_draft_reused"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox WHERE reply_to_inbound_id='INB-AIM1'").fetchone()[0], 1)
        finally:
            conn.close()

    def test_manual_ai_review_draft_accepts_human_clarification_for_hard_risk(self):
        import email_ai_service as EAIS

        self._customer("CUS-AIM2", "AI Manual Hard", status="已回复", tz="Asia/Singapore")
        self._contact("CON-AIM2", "CUS-AIM2", "Buyer")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("UPDATE contacts SET email='hardrisk@example.com' WHERE id='CON-AIM2'")
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-AIM2","CUS-AIM2","CON-AIM2","email","in","客户回复","2026-09-28 09:55:00",
                 "Re: compound","Please quote your compound","test","src-aim2",now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                 from_name,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                 kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-AIM2","INBOX","1","502","<aim2@example.com>","<aim2@example.com>",
                 '["<older2@example.com>"]',"Buyer","hardrisk@example.com","[]","[]","Re: compound",
                 "Please quote your compound","[]","2026-09-28 09:55:00","reply","applied",
                 "CUS-AIM2","CON-AIM2","EVT-AIM2",now,now))
            _, context = EAIS.build_context(conn, "INB-AIM2")
            ihash = EAIS._input_hash(context)
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,
                 requested_products_json,unsupported_products_json,requested_actions_json,questions_json,
                 reply_subject,reply_body,risk_flags_json,created_at,updated_at,analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-AIM2","INB-AIM2","CUS-AIM2","EVT-AIM2","fake","test",ihash,"needs_review",
                 "[]","[]","[]","[]","Re: compound","Potentially unsafe quote.",
                 '["unsupported compound requires clarification"]',now,now,now))
            with self.assertRaises(EAIS.EmailAIServiceError):
                EAIS.create_manual_review_draft(conn, "INB-AIM2", actor="web")

            result = EAIS.create_manual_review_draft(
                conn, "INB-AIM2", actor="web",
                subject="Re: compound",
                body_text="Could you please confirm whether by compound you mean an HFFR cable compound or one of the antioxidant additives?",
            )
            conn.commit()
            self.assertTrue(result["manual_review_draft_created"])
            self.assertTrue(result["human_authored_override"])
            outbox = conn.execute("SELECT * FROM email_outbox WHERE id=?", (result["reply_outbox_id"],)).fetchone()
            self.assertEqual(outbox["status"], "awaiting_approval")
            self.assertEqual(outbox["approval_status"], "awaiting_approval")
            self.assertEqual(outbox["reply_to_inbound_id"], "INB-AIM2")
            self.assertEqual(outbox["in_reply_to"], "<aim2@example.com>")
            self.assertIn("<older2@example.com>", outbox["references_json"])
            self.assertIn("<aim2@example.com>", outbox["references_json"])
            self.assertIn("Could you please confirm whether by compound", outbox["body_text"])
            import router_email as RE
            updated = RE.update_email_draft(
                result["reply_outbox_id"],
                RE.EmailDraftPatch(body_text="Updated direct quotation text only", reason="test reply edit"),
            )
            self.assertIn("Updated direct quotation text only", updated["item"]["body_text"])
            self.assertIn("Original Message", updated["item"]["body_text"])
            self.assertIn("Please quote your compound", updated["item"]["body_text"])
            self.assertIn("<blockquote", updated["item"]["body_html"])

            broken = db.get_conn()
            try:
                broken.execute(
                    "UPDATE email_outbox SET body_text='Broken reply only',body_html=NULL WHERE id=?",
                    (result["reply_outbox_id"],),
                )
                broken.commit()
            finally:
                broken.close()
            with self.assertRaises(Exception) as cm:
                RE.approve_email_draft(
                    result["reply_outbox_id"],
                    RE.EmailApprovalIn(expected_content_hash="irrelevant"),
                )
            self.assertIn("缺少可见的原邮件引用", str(getattr(cm.exception, "detail", cm.exception)))
        finally:
            conn.close()

    def test_whatsapp_reply_assist_is_advisory_reused_and_creates_no_outbox(self):
        import whatsapp_reply_assist_service as WRAS

        self._customer("CUS-WRA1", "WA Assist", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-WRA1", "CUS-WRA1", "Buyer", whatsapp="+8613000000001")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-WRA1", "CUS-WRA1", "CON-WRA1", "whatsapp", "in", "客户回复",
                 "2026-09-24 15:00:00", "Please send TDS", "wa_history_bridge", "src-wra1", now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,timestamp_text,message_type,body,match_status,
                 customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAI-WRA1", "8613000000001", "wra1", "inbound", "2026-09-24 15:00:00", "text",
                 "Please send TDS", "imported", "CUS-WRA1", "CON-WRA1", "EVT-WRA1", now, now))
            conn.commit()
            original = WRAS.AIP.generate_whatsapp_reply
            WRAS.AIP.generate_whatsapp_reply = lambda context: {
                "summary": "客户索要 TDS。",
                "suggested_next_step": "核对对应产品 TDS 后回复。",
                "suggested_message": "Thanks for your message. I’ll check the relevant TDS and send you the confirmed file shortly.",
                "confidence": 0.9,
                "risk_flags": [],
            }
            try:
                first = WRAS.analyze_event(conn, "EVT-WRA1")
                second = WRAS.analyze_event(conn, "EVT-WRA1")
            finally:
                WRAS.AIP.generate_whatsapp_reply = original
            conn.commit()
            self.assertEqual(first["status"], "analyzed")
            self.assertEqual(first["risk_flags"], [])
            self.assertFalse(first["reused"])
            self.assertTrue(second["reused"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
        finally:
            conn.close()

    def test_whatsapp_reply_provider_failure_alerts_needs_human_and_success_recovers(self):
        import app as APP
        import inbound_reply_task_service as IRT
        import whatsapp_reply_assist_service as WRAS

        self._customer("CUS-WRA-FAIL", "WA Provider Fail", status="已回复", tz="Asia/Shanghai")
        self._contact(
            "CON-WRA-FAIL", "CUS-WRA-FAIL", "Buyer",
            whatsapp="+8613000000098",
        )
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO events
                   (id,customer_id,contact_id,channel,direction,event_type,
                    occurred_at_bj,body,source,source_hash,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "EVT-WRA-FAIL","CUS-WRA-FAIL","CON-WRA-FAIL",
                    "whatsapp","in","客户回复","2026-09-24 16:00:00",
                    "Please send TDS","wa_history_bridge","src-wra-fail",now,
                ),
            )
            conn.execute(
                """INSERT INTO whatsapp_inbound
                   (id,phone_e164,message_key,direction,timestamp_text,message_type,
                    body,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "WAI-WRA-FAIL","8613000000098","wra-fail","inbound",
                    "2026-09-24 16:00:00","text","Please send TDS","imported",
                    "CUS-WRA-FAIL","CON-WRA-FAIL","EVT-WRA-FAIL",now,now,
                ),
            )
            review = IRT.ensure_reply_review_task(
                conn,
                "CUS-WRA-FAIL",
                reply_event_id="EVT-WRA-FAIL",
                channel="whatsapp",
                body="Please send TDS",
                reply_at_bj="2026-09-24 16:00:00",
            )
            conn.commit()
        finally:
            conn.close()

        original = WRAS.AIP.generate_whatsapp_reply
        def fail_provider(context):
            raise WRAS.AIP.EmailAIError("Codex provider timed out after 90s")
        WRAS.AIP.generate_whatsapp_reply = fail_provider
        try:
            with self.assertRaises(APP.HTTPException) as cm:
                APP.reply_review_whatsapp_suggest(review["id"])
        finally:
            WRAS.AIP.generate_whatsapp_reply = original
        self.assertEqual(cm.exception.status_code, 503)

        conn = db.get_conn()
        try:
            task = conn.execute(
                "SELECT status,processing_state FROM tasks WHERE id=?",
                (review["id"],),
            ).fetchone()
            self.assertEqual(task["status"], "open")
            self.assertEqual(task["processing_state"], "needs_human")
            assist = conn.execute(
                """SELECT status,error,reply_outbox_id FROM whatsapp_reply_assist
                   WHERE event_id='EVT-WRA-FAIL'"""
            ).fetchone()
            self.assertIsNotNone(assist)
            self.assertEqual(assist["status"], "failed")
            self.assertIn("timed out", assist["error"])
            self.assertIsNone(assist["reply_outbox_id"])
            notice = conn.execute(
                """SELECT kind,severity,is_resolved,occurrence_count,body
                   FROM crm_notifications
                   WHERE dedupe_key='whatsapp-reply-ai:EVT-WRA-FAIL'"""
            ).fetchone()
            self.assertIsNotNone(notice)
            self.assertEqual(notice["kind"], "agent_ai_failure")
            self.assertEqual(notice["severity"], "error")
            self.assertEqual(notice["is_resolved"], 0)
            self.assertEqual(notice["occurrence_count"], 1)
            self.assertIn("未创建新的 WhatsApp 发送草稿", notice["body"])
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM whatsapp_outbox WHERE customer_id='CUS-WRA-FAIL'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

        WRAS.AIP.generate_whatsapp_reply = lambda context: {
            "summary": "客户索要 TDS。",
            "suggested_next_step": "核对对应 TDS 后人工确认回复。",
            "suggested_message": (
                "Thanks for your message. I’ll check the relevant TDS "
                "and get back to you with the confirmed file."
            ),
            "confidence": 0.9,
            "risk_flags": [],
        }
        try:
            recovered = APP.reply_review_whatsapp_suggest(review["id"])
        finally:
            WRAS.AIP.generate_whatsapp_reply = original
        self.assertTrue(recovered["ok"])

        conn = db.get_conn()
        try:
            task = conn.execute(
                "SELECT processing_state FROM tasks WHERE id=?",
                (review["id"],),
            ).fetchone()
            self.assertEqual(task["processing_state"], "idle")
            notice = conn.execute(
                """SELECT is_resolved FROM crm_notifications
                   WHERE dedupe_key='whatsapp-reply-ai:EVT-WRA-FAIL'"""
            ).fetchone()
            self.assertEqual(notice["is_resolved"], 1)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM whatsapp_outbox WHERE customer_id='CUS-WRA-FAIL'"
                ).fetchone()[0],
                0,
            )
        finally:
            conn.close()

    def test_reply_review_exposes_verified_whatsapp_identity(self):
        import app as APP
        import inbound_reply_task_service as IRT

        self._customer("CUS-WID1", "WA Identity", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-WID1", "CUS-WID1", "Buyer", whatsapp="+8613000000091")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-WID1","CUS-WID1","CON-WID1","whatsapp","in","客户回复","2026-09-24 15:05:00","Please send TDS","wa_history_bridge","src-wid1",now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,timestamp_text,message_type,body,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAI-WID1","8613000000091","wid1","inbound","2026-09-24 15:05:00","text","Please send TDS","imported","CUS-WID1","CON-WID1","EVT-WID1",now,now))
            review=IRT.ensure_reply_review_task(conn,"CUS-WID1",reply_event_id="EVT-WID1",channel="whatsapp",body="Please send TDS",reply_at_bj="2026-09-24 15:05:00")
            conn.commit()
        finally:
            conn.close()
        result=APP.reply_review_context(review["id"])
        ident=result["whatsapp_identity"]
        self.assertTrue(ident["identity_verified"])
        self.assertEqual(ident["verified_phone_e164"],"8613000000091")
        self.assertEqual(ident["inbound_phone_e164"],"8613000000091")
        self.assertEqual(ident["blocking_reasons"],[])
        self.assertIn("configured",result["ai_provider"])

    def test_reply_review_exposes_whatsapp_identity_mismatch_and_draft_blocks(self):
        import app as APP
        import inbound_reply_task_service as IRT
        import whatsapp_reply_assist_service as WRAS
        from fastapi import HTTPException

        self._customer("CUS-WID2", "WA Identity Mismatch", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-WID2", "CUS-WID2", "Buyer", whatsapp="+8613000000092")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-WID2","CUS-WID2","CON-WID2","whatsapp","in","客户回复","2026-09-24 15:06:00","Hello","wa_history_bridge","src-wid2",now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,timestamp_text,message_type,body,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAI-WID2","8613999999999","wid2","inbound","2026-09-24 15:06:00","text","Hello","imported","CUS-WID2","CON-WID2","EVT-WID2",now,now))
            review=IRT.ensure_reply_review_task(conn,"CUS-WID2",reply_event_id="EVT-WID2",channel="whatsapp",body="Hello",reply_at_bj="2026-09-24 15:06:00")
            conn.execute("""INSERT INTO whatsapp_reply_assist
                (id,event_id,customer_id,contact_id,provider,prompt_version,input_hash,status,summary,suggested_next_step,suggested_message,risk_flags_json,created_at,updated_at,analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WRA-WID2","EVT-WID2","CUS-WID2","CON-WID2","test","v","h","analyzed","s","n","Thanks for your message.","[]",now,now,now))
            conn.commit()
        finally:
            conn.close()
        context=APP.reply_review_context(review["id"])
        self.assertFalse(context["whatsapp_identity"]["identity_verified"])
        self.assertIn("入站号码与联系人 WhatsApp 不一致",context["whatsapp_identity"]["blocking_reasons"])
        with self.assertRaises(HTTPException) as ctx:
            APP.reply_review_whatsapp_draft(review["id"],APP.WhatsAppReplyDraftIn(message="Thanks for your message.",send_at_beijing="2099-01-01 10:30"))
        self.assertEqual(ctx.exception.status_code,409)
        self.assertIn("不一致",str(ctx.exception.detail))

    def test_whatsapp_reply_assist_flags_price_claim_and_blocks_draft(self):
        import app as APP
        import inbound_reply_task_service as IRT
        import whatsapp_reply_assist_service as WRAS
        from fastapi import HTTPException

        self._customer("CUS-WRA2", "WA Risk", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-WRA2", "CUS-WRA2", "Buyer", whatsapp="+8613000000002")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-WRA2", "CUS-WRA2", "CON-WRA2", "whatsapp", "in", "客户回复",
                 "2026-09-24 15:10:00", "Price?", "wa_history_bridge", "src-wra2", now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,timestamp_text,message_type,body,match_status,
                 customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAI-WRA2", "8613000000002", "wra2", "inbound", "2026-09-24 15:10:00", "text",
                 "Price?", "imported", "CUS-WRA2", "CON-WRA2", "EVT-WRA2", now, now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-WRA2", reply_event_id="EVT-WRA2", channel="whatsapp",
                body="Price?", reply_at_bj="2026-09-24 15:10:00",
            )
            original = WRAS.AIP.generate_whatsapp_reply
            WRAS.AIP.generate_whatsapp_reply = lambda context: {
                "summary": "客户询价。", "suggested_next_step": "核价后回复。",
                "suggested_message": "Our price is USD 2.80/kg CIF Busan.",
                "confidence": 0.8, "risk_flags": [],
            }
            try:
                assist = WRAS.analyze_event(conn, "EVT-WRA2")
            finally:
                WRAS.AIP.generate_whatsapp_reply = original
            conn.commit()
            self.assertEqual(assist["status"], "needs_review")
            self.assertIn("price_claim_in_suggested_message", assist["risk_flags"])
        finally:
            conn.close()
        with self.assertRaises(HTTPException) as ctx:
            APP.reply_review_whatsapp_draft(review["id"], APP.WhatsAppReplyDraftIn(
                message="Our price is USD 2.80/kg CIF Busan.", send_at_beijing="2099-01-01 10:00"
            ))
        self.assertEqual(ctx.exception.status_code, 409)

    def test_whatsapp_safe_suggestion_requires_explicit_draft_action_and_enters_approval(self):
        import app as APP
        import inbound_reply_task_service as IRT
        import whatsapp_reply_assist_service as WRAS

        self._customer("CUS-WRA3", "WA Draft", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-WRA3", "CUS-WRA3", "Buyer", whatsapp="+8613000000003")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-WRA3", "CUS-WRA3", "CON-WRA3", "whatsapp", "in", "客户回复",
                 "2026-09-24 15:20:00", "Please send COA", "wa_history_bridge", "src-wra3", now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,timestamp_text,message_type,body,match_status,
                 customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAI-WRA3", "8613000000003", "wra3", "inbound", "2026-09-24 15:20:00", "text",
                 "Please send COA", "imported", "CUS-WRA3", "CON-WRA3", "EVT-WRA3", now, now))
            review = IRT.ensure_reply_review_task(
                conn, "CUS-WRA3", reply_event_id="EVT-WRA3", channel="whatsapp",
                body="Please send COA", reply_at_bj="2026-09-24 15:20:00",
            )
            original = WRAS.AIP.generate_whatsapp_reply
            WRAS.AIP.generate_whatsapp_reply = lambda context: {
                "summary": "客户索要 COA。", "suggested_next_step": "核对批次和 COA 后回复。",
                "suggested_message": "Thanks for your message. I’ll check the relevant COA and get back to you with the confirmed file.",
                "confidence": 0.91, "risk_flags": [],
            }
            try:
                assist = WRAS.analyze_event(conn, "EVT-WRA3")
            finally:
                WRAS.AIP.generate_whatsapp_reply = original
            conn.commit()
            self.assertEqual(assist["status"], "analyzed")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0], 0)
        finally:
            conn.close()

        created = APP.reply_review_whatsapp_draft(review["id"], APP.WhatsAppReplyDraftIn(
            message="Thanks for your message. I’ll check the relevant COA and get back to you with the confirmed file.",
            send_at_beijing="2099-01-01 10:00", mode="confirm_before_send",
        ))
        self.assertTrue(created["created"])
        conn = db.get_conn()
        try:
            outbox = conn.execute("SELECT * FROM whatsapp_outbox WHERE id=?", (created["outbox_id"],)).fetchone()
            review_row = conn.execute("SELECT status FROM tasks WHERE id=?", (review["id"],)).fetchone()
            assist_row = conn.execute("SELECT reply_outbox_id FROM whatsapp_reply_assist WHERE event_id='EVT-WRA3'").fetchone()
            self.assertEqual(outbox["status"], "awaiting_approval")
            self.assertEqual(outbox["approval_status"], "awaiting_approval")
            self.assertEqual(outbox["mode"], "confirm_before_send")
            self.assertIsNone(outbox["task_id"])
            self.assertEqual(review_row["status"], "open")
            self.assertEqual(assist_row["reply_outbox_id"], outbox["id"])
        finally:
            conn.close()
        again = APP.reply_review_whatsapp_draft(review["id"], APP.WhatsAppReplyDraftIn(
            message="edited text should not create second active draft", send_at_beijing="2099-01-01 10:30"
        ))
        self.assertFalse(again["created"])
        self.assertEqual(again["outbox_id"], created["outbox_id"])
    def test_newer_reply_invalidates_old_email_and_whatsapp_ai_drafts(self):
        import reply_draft_context_guard as RDG

        self._customer("CUS-ST1", "Stale Drafts", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-ST1", "CUS-ST1", "Buyer", whatsapp="+8613000000101")
        conn = db.get_conn()
        try:
            now = db.now_str()
            for eid, channel, at, body in [
                ("EVT-STOLD", "email", "2026-09-24 10:00:00", "Please send TDS"),
                ("EVT-STNEW", "whatsapp", "2026-09-24 11:00:00", "Also please quote AO-1010"),
            ]:
                conn.execute("""INSERT INTO events
                    (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (eid, "CUS-ST1", "CON-ST1", channel, "in", "客户回复", at, body, "test", "src-"+eid, now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,from_addr,to_json,cc_json,
                 subject,body_text,attachments_json,received_at_bj,kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-ST1","INBOX","1","501","<st1>","[]","buyer@example.com","[]","[]","Re: TDS","Please send TDS","[]",
                 "2026-09-24 10:00:00","reply","applied","CUS-ST1","CON-ST1","EVT-STOLD",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,reply_to_inbound_id,to_addr,subject,body_text,status,approval_status,content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ST1","CUS-ST1","CON-ST1","INB-ST1","buyer@example.com","Re: TDS","Draft reply",
                 "awaiting_approval","awaiting_approval","ehash",now,now))
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,risk_flags_json,reply_subject,reply_body,reply_outbox_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-ST1","INB-ST1","CUS-ST1","EVT-STOLD","test","v","ih","analyzed","[]","Re: TDS","Draft reply","EML-ST1",now,now))

            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ST1","CUS-ST1","CON-ST1","Buyer","8613000000101","Old WA reply","2099-01-01 10:00","confirm_before_send",
                 "approved","approved","whash",now,now))
            conn.execute("""INSERT INTO whatsapp_reply_assist
                (id,event_id,customer_id,contact_id,provider,prompt_version,input_hash,status,risk_flags_json,suggested_message,reply_outbox_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WRA-ST1","EVT-STOLD","CUS-ST1","CON-ST1","test","v","wih","analyzed","[]","Old WA reply","WAO-ST1",now,now))
            result = RDG.invalidate_for_new_reply(
                conn, "CUS-ST1", new_event_id="EVT-STNEW", new_reply_at_bj="2026-09-24 11:00:00"
            )
            conn.commit()
            self.assertEqual(result["staleEmailAssists"], 1)
            self.assertEqual(result["staleWhatsAppAssists"], 1)
            self.assertEqual(result["emailDraftsCancelled"], 1)
            self.assertEqual(result["whatsappDraftsCancelled"], 1)
            self.assertEqual(conn.execute("SELECT status FROM email_reply_analysis WHERE id='AIR-ST1'").fetchone()["status"], "stale")
            self.assertEqual(conn.execute("SELECT status FROM whatsapp_reply_assist WHERE id='WRA-ST1'").fetchone()["status"], "stale")
            self.assertEqual(conn.execute("SELECT status FROM email_outbox WHERE id='EML-ST1'").fetchone()["status"], "cancelled")
            wa = conn.execute("SELECT status,approval_status FROM whatsapp_outbox WHERE id='WAO-ST1'").fetchone()
            self.assertEqual(wa["status"], "cancelled")
            self.assertEqual(wa["approval_status"], "revoked")
        finally:
            conn.close()

    def test_scheduled_whatsapp_old_context_requests_transport_cancellation(self):
        import reply_draft_context_guard as RDG

        self._customer("CUS-ST2", "Scheduled Stale", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-ST2", "CUS-ST2", "Buyer", whatsapp="+8613000000102")
        conn = db.get_conn()
        original = RDG.WSC.cancel_task
        try:
            now = db.now_str()
            for eid, at in [("EVT-ST2OLD","2026-09-24 10:00:00"),("EVT-ST2NEW","2026-09-24 10:30:00")]:
                conn.execute("""INSERT INTO events
                    (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (eid,"CUS-ST2","CON-ST2","whatsapp","in","客户回复",at,"msg","test","src-"+eid,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,
                 content_hash,approved_content_hash,bridge_task_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ST2","CUS-ST2","CON-ST2","Buyer","8613000000102","old reply","2099-01-01 10:00","confirm_before_send",
                 "scheduled","approved","hash-st2","hash-st2","BR-ST2",now,now))
            conn.execute("""INSERT INTO whatsapp_reply_assist
                (id,event_id,customer_id,contact_id,provider,prompt_version,input_hash,status,risk_flags_json,suggested_message,reply_outbox_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WRA-ST2","EVT-ST2OLD","CUS-ST2","CON-ST2","test","v","ih","analyzed","[]","old reply","WAO-ST2",now,now))
            calls=[]
            RDG.WSC.cancel_task=lambda **kw: calls.append(kw) or {"ok":True,"state":"cancel_requested","id":"BR-ST2"}
            result=RDG.invalidate_for_new_reply(conn,"CUS-ST2",new_event_id="EVT-ST2NEW",new_reply_at_bj="2026-09-24 10:30:00")
            conn.commit()
            self.assertEqual(result["whatsappCancellationRequested"],1)
            self.assertEqual(len(calls),1)
            row=conn.execute("SELECT status,needs_attention,error FROM whatsapp_outbox WHERE id='WAO-ST2'").fetchone()
            self.assertEqual(row["status"],"scheduled")
            self.assertEqual(row["needs_attention"],1)
            self.assertIn("等待扩展确认",row["error"])
        finally:
            RDG.WSC.cancel_task=original
            conn.close()

    def test_context_invalidation_requires_reliable_new_reply_time(self):
        import reply_draft_context_guard as RDG

        self._customer("CUS-ST3", "No Time Stale Guard", status="已回复", tz=None)
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-ST3OLD","CUS-ST3","email","in","客户回复","2026-09-24 10:00:00","old","test","src-st3old",now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,to_json,cc_json,attachments_json,
                 received_at_bj,kind,match_status,customer_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-ST3","INBOX","1","601","<st3>","[]","[]","[]","[]","2026-09-24 10:00:00","reply","applied","CUS-ST3","EVT-ST3OLD",now,now))
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,risk_flags_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-ST3","INB-ST3","CUS-ST3","EVT-ST3OLD","test","v","ih","analyzed","[]",now,now))
            result=RDG.invalidate_for_new_reply(conn,"CUS-ST3",new_event_id="EVT-UNKNOWN",new_reply_at_bj=None)
            self.assertTrue(result["skippedNoTimestamp"])
            self.assertEqual(conn.execute("SELECT status FROM email_reply_analysis WHERE id='AIR-ST3'").fetchone()["status"],"analyzed")
        finally:
            conn.close()

    def test_old_reply_ai_cannot_be_regenerated_after_newer_reply(self):
        import whatsapp_reply_assist_service as WRAS

        self._customer("CUS-ST4", "Stale AI Guard", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-ST4", "CUS-ST4", "Buyer", whatsapp="+8613000000104")
        conn=db.get_conn()
        try:
            now=db.now_str()
            for eid,at in [("EVT-ST4OLD","2026-09-24 09:00:00"),("EVT-ST4NEW","2026-09-24 09:10:00")]:
                conn.execute("""INSERT INTO events
                    (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (eid,"CUS-ST4","CON-ST4","whatsapp","in","客户回复",at,"message","test","src-"+eid,now))
            with self.assertRaises(WRAS.WhatsAppReplyAssistError) as ctx:
                WRAS.build_context(conn,"EVT-ST4OLD")
            self.assertIn("newer customer reply",str(ctx.exception))
        finally:
            conn.close()

    def test_approval_queues_expose_stale_reply_context(self):
        import router_email as RE
        import router_whatsapp as RW

        self._customer("CUS-VIS1", "Stale Visible", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-VIS1", "CUS-VIS1", "Buyer", whatsapp="+8613000000201")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("UPDATE contacts SET email='visible@example.com' WHERE id='CON-VIS1'")
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-VIS1","CUS-VIS1","CON-VIS1","whatsapp","in","客户回复","2026-09-24 09:00:00","old reply","test","src-vis1",now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,from_addr,to_json,cc_json,attachments_json,
                 received_at_bj,kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-VIS1","INBOX","1","701","<vis1>","[]","visible@example.com","[]","[]","[]",
                 "2026-09-24 09:00:00","reply","applied","CUS-VIS1","CON-VIS1","EVT-VIS1",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,reply_to_inbound_id,to_addr,subject,body_text,send_at_beijing,status,approval_status,
                 content_hash,email_mcp_msgid,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-VIS1","CUS-VIS1","CON-VIS1","INB-VIS1","visible@example.com","Re: old","old draft","2099-01-01 09:00",
                 "scheduled","approved","eh-vis1","MCP-VIS1",1,now,now))
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,risk_flags_json,reply_outbox_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-VIS1","INB-VIS1","CUS-VIS1","EVT-VIS1","test","v","ih","stale","[]","EML-VIS1",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,
                 bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-VIS1","CUS-VIS1","CON-VIS1","Buyer","8613000000201","old wa","2099-01-01 09:00","confirm_before_send",
                 "scheduled","approved","wh-vis1","BR-VIS1","pending",1,now,now))
            conn.execute("""INSERT INTO whatsapp_reply_assist
                (id,event_id,customer_id,contact_id,provider,prompt_version,input_hash,status,risk_flags_json,suggested_message,reply_outbox_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WRA-VIS1","EVT-VIS1","CUS-VIS1","CON-VIS1","test","v","wih","stale","[]","old wa","WAO-VIS1",now,now))
            conn.commit()
        finally:
            conn.close()
        emails=RE.list_email_approvals()["items"]
        wa=RW.list_whatsapp_approvals()["items"]
        e=next(x for x in emails if x["id"]=="EML-VIS1")
        w=next(x for x in wa if x["id"]=="WAO-VIS1")
        self.assertEqual(e["ai_analysis_status"],"stale")
        self.assertEqual(w["reply_assist_status"],"stale")
        self.assertEqual(w["reply_context_event_id"],"EVT-VIS1")

    def test_approval_queues_expose_reply_source_context_for_human_review(self):
        import router_email as RE
        import router_whatsapp as RW

        self._customer("CUS-CTX1", "Approval Context", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-CTX1", "CUS-CTX1", "Buyer", whatsapp="+8613000000088")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("UPDATE contacts SET email=? WHERE id=?", ("buyer@example.com", "CON-CTX1"))
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,subject,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-CTX1","CUS-CTX1","CON-CTX1","email","in","客户回复","2026-09-24 14:00:00","Re: TDS","Please send the updated TDS.","test","ctx1",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-CTX2","CUS-CTX1","CON-CTX1","whatsapp","in","客户回复","2026-09-24 14:10:00","Can you also share COA?","test","ctx2",now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-CTX1","INBOX","1","901","<ctx1>","[]","buyer@example.com","[]","[]","Re: TDS","Please send the updated TDS.","[]","2026-09-24 14:00:00","reply","applied","CUS-CTX1","CON-CTX1","EVT-CTX1",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-CTX1","CUS-CTX1","CON-CTX1","buyer@example.com","Re: TDS","Attached.","awaiting_approval","awaiting_approval","h",now,now))
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,event_id,customer_id,provider,prompt_version,input_hash,status,summary,risk_flags_json,reply_outbox_id,created_at,updated_at,analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("ERA-CTX1","INB-CTX1","EVT-CTX1","CUS-CTX1","test","v","h","analyzed","TDS request","[]","EML-CTX1",now,now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-CTX1","CUS-CTX1","CON-CTX1","Buyer","8613000000088","Sure, I will check the COA.","2099-01-01 10:00","confirm_before_send","awaiting_approval","awaiting_approval","h",now,now))
            conn.execute("""INSERT INTO whatsapp_reply_assist
                (id,event_id,customer_id,contact_id,provider,prompt_version,input_hash,status,summary,suggested_message,risk_flags_json,reply_outbox_id,created_at,updated_at,analyzed_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WRA-CTX1","EVT-CTX2","CUS-CTX1","CON-CTX1","test","v","h","analyzed","COA request","Sure, I will check the COA.","[]","WAO-CTX1",now,now,now))
            conn.commit()
        finally:
            conn.close()
        e=next(x for x in RE.list_email_approvals()["items"] if x["id"]=="EML-CTX1")
        w=next(x for x in RW.list_whatsapp_approvals()["items"] if x["id"]=="WAO-CTX1")
        self.assertEqual(e["reply_context_event_id"],"EVT-CTX1")
        self.assertEqual(e["reply_context_subject"],"Re: TDS")
        self.assertEqual(e["reply_context_body"],"Please send the updated TDS.")
        self.assertEqual(e["reply_context_occurred_at_bj"],"2026-09-24 14:00:00")
        self.assertEqual(w["reply_context_event_id"],"EVT-CTX2")
        self.assertEqual(w["reply_context_body"],"Can you also share COA?")
        self.assertEqual(w["reply_context_channel"],"whatsapp")
        self.assertEqual(e["ai_analysis_id"],"ERA-CTX1")
        self.assertEqual(e["ai_analysis_status"],"analyzed")
        self.assertEqual(w["reply_assist_id"],"WRA-CTX1")
        self.assertEqual(w["reply_assist_status"],"analyzed")
        self.assertEqual(w["reply_assist_summary"],"COA request")

    def test_failed_email_can_change_time_only_after_transport_not_found_and_requires_reapproval(self):
        import router_email as RE

        self._customer("CUS-ETIME1", "Expired Time", status="待审批", tz="America/Los_Angeles")
        self._contact("CON-ETIME1", "CUS-ETIME1", "Buyer")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("UPDATE contacts SET email=? WHERE id=?", ("buyer@expired.example", "CON-ETIME1"))
            row={
                "to_addr":"buyer@expired.example","cc":None,"subject":"DBDPE sourcing",
                "body_text":"Hello","body_html":None,"attachments_json":"[]",
                "send_at_beijing":"2026-10-01 06:55",
            }
            content_hash=RE.EOS.compute_content_hash(row)
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,attachments_json,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,approved_at,approved_by,error,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ETIME1","CUS-ETIME1","CON-ETIME1",row["to_addr"],row["subject"],row["body_text"],"[]",row["send_at_beijing"],
                 "failed","approved",content_hash,content_hash,now,"user","新建定时邮件的发送时间必须晚于当前时间",1,now,now))
            conn.commit()
        finally:
            conn.close()

        old_job=RE.EMC.job
        RE.EMC.job=lambda external_id: {"status":"not_found","external_id":external_id}
        try:
            out=RE.reschedule_failed_email("EML-ETIME1",RE.EmailRescheduleIn(
                expected_content_hash=content_hash,
                send_at_beijing="2099-01-02 10:00",
                reason="test expired schedule time",
            ))
        finally:
            RE.EMC.job=old_job

        item=out["item"]
        self.assertEqual(item["send_at_beijing"],"2099-01-02 10:00")
        self.assertEqual(item["status"],"awaiting_approval")
        self.assertEqual(item["approval_status"],"awaiting_approval")
        self.assertIsNone(item["approved_content_hash"])
        self.assertFalse(item["approval_valid"])
        self.assertIsNone(item["error"])
        self.assertEqual(item["needs_attention"],0)
        self.assertNotEqual(item["content_hash"],content_hash)

    def test_expired_email_can_send_now_after_transport_not_found(self):
        import router_email as RE

        self._customer("CUS-ETIME2", "Expired Immediate", status="背调中", tz="Asia/Shanghai")
        self._contact("CON-ETIME2", "CUS-ETIME2", "Buyer", email="buyer@acmecorp.com")
        conn=db.get_conn()
        try:
            now=db.now_str()
            row={
                "to_addr":"buyer@acmecorp.com","cc":None,"subject":"AO sourcing",
                "body_text":"Hello buyer","body_html":None,"attachments_json":"[]",
                "send_at_beijing":"2000-01-01 10:00",
            }
            content_hash=RE.EOS.compute_content_hash(row)
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,attachments_json,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,approved_at,approved_by,error,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ETIME2","CUS-ETIME2","CON-ETIME2",row["to_addr"],row["subject"],row["body_text"],"[]",row["send_at_beijing"],
                 "failed","approved",content_hash,content_hash,now,"user","发送时间必须晚于当前时间",1,now,now))
            conn.commit()
        finally:
            conn.close()

        old_health,old_job,old_send=RE.EMC.health,RE.EMC.job,RE.EMC.send_now
        RE.EMC.health=lambda:{"ok":True}
        RE.EMC.job=lambda external_id:{"status":"not_found","external_id":external_id}
        RE.EMC.send_now=lambda payload:{
            "status":"sent","external_id":payload["external_id"],"request_hash":payload["request_hash"],
            "msgid":"MCP-ETIME2","smtp_message_id":"<etime2@example>","smtp_status":"sent",
            "sent_at":db.now_str(),"recipient_results":[],
        }
        try:
            out=RE.send_expired_email_now("EML-ETIME2",RE.EmailDispatchIn(
                expected_content_hash=content_hash,reason="expired send now test"))
        finally:
            RE.EMC.health,RE.EMC.job,RE.EMC.send_now=old_health,old_job,old_send

        self.assertEqual(out["item"]["status"],"sent")
        self.assertEqual(out["mcp_result"]["status"],"sent")
        conn=db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE customer_id='CUS-ETIME2' AND channel='email' AND direction='out'").fetchone()[0],1)
        finally:
            conn.close()

    def test_approved_expired_email_can_change_time_and_returns_to_approval(self):
        import router_email as RE

        self._customer("CUS-ETIME3", "Expired Approved", status="待审批", tz="Europe/Rome")
        self._contact("CON-ETIME3", "CUS-ETIME3", "Buyer", email="buyer@clientcorp.com")
        conn=db.get_conn()
        try:
            now=db.now_str()
            row={
                "to_addr":"buyer@clientcorp.com","cc":None,"subject":"CIF offer",
                "body_text":"Offer","body_html":None,"attachments_json":"[]",
                "send_at_beijing":"2000-01-01 10:00",
            }
            content_hash=RE.EOS.compute_content_hash(row)
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,attachments_json,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,approved_at,approved_by,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ETIME3","CUS-ETIME3","CON-ETIME3",row["to_addr"],row["subject"],row["body_text"],"[]",row["send_at_beijing"],
                 "approved","approved",content_hash,content_hash,now,"user",now,now))
            conn.commit()
        finally:
            conn.close()
        old_job=RE.EMC.job
        RE.EMC.job=lambda external_id:{"status":"not_found","external_id":external_id}
        try:
            out=RE.reschedule_failed_email("EML-ETIME3",RE.EmailRescheduleIn(
                expected_content_hash=content_hash,send_at_beijing="2099-01-02 10:00",reason="approved expired reschedule"))
        finally:
            RE.EMC.job=old_job
        self.assertEqual(out["item"]["status"],"awaiting_approval")
        self.assertEqual(out["item"]["approval_status"],"awaiting_approval")
        self.assertEqual(out["item"]["send_at_beijing"],"2099-01-02 10:00")
        self.assertFalse(out["item"]["approval_valid"])

    def test_failed_retry_guards_block_records_with_sent_evidence(self):
        import router_email as RE
        import router_whatsapp as RW
        from fastapi import HTTPException

        self._customer("CUS-RETRY1", "Retry Guard", status="已发送", tz="Asia/Shanghai")
        self._contact("CON-RETRY1", "CUS-RETRY1", "Buyer", whatsapp="+8613000000099")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("UPDATE contacts SET email=? WHERE id=?", ("retry@example.com", "CON-RETRY1"))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,content_hash,approved_content_hash,approved_at,approved_by,sent_at,smtp_status,crm_event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-RETRY1","CUS-RETRY1","CON-RETRY1","retry@example.com","Re: quote","Sent already","failed","approved","h","h",now,"user","2026-09-24 15:00:00","sent",None,now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,approved_content_hash,approved_at,approved_by,bridge_task_id,sent_event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-RETRY1","CUS-RETRY1","CON-RETRY1","Buyer","8613000000099","Sent already","2099-01-01 10:00","confirm_before_send","failed","approved","h","h",now,"user","BR-RETRY1",None,now,now))
            conn.commit()
            with self.assertRaises(HTTPException) as email_ctx:
                RE._recover_failed_schedule_for_retry(conn,"EML-RETRY1","h")
            self.assertEqual(email_ctx.exception.status_code,409)
        finally:
            conn.close()
        with self.assertRaises(HTTPException) as wa_ctx:
            RW.reschedule_whatsapp_outbox("WAO-RETRY1",RW.WhatsAppRescheduleIn(expected_content_hash="h",send_at_beijing="2099-01-02 10:00"))
        self.assertEqual(wa_ctx.exception.status_code,409)

    def test_attention_center_bounce_ack_removes_queue_but_preserves_evidence(self):
        import router_email as RE
        import notification_service as NS

        self._customer("CUS-ATTN1", "Attention Bounce", status="已发邮件", tz="Asia/Shanghai")
        self._contact("CON-ATTN1", "CUS-ATTN1", "Buyer")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("UPDATE contacts SET email=?,is_do_not_send=1,verify_result='退信' WHERE id=?", ("bounce@example.com","CON-ATTN1"))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,content_hash,needs_attention,delivery_status,last_bounce_reason,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ATTN1","CUS-ATTN1","CON-ATTN1","bounce@example.com","Hello","x","sent","approved","h",1,"bounced","5.1.1",now,now))
            NS.upsert_notification(conn,dedupe_key="email-bounce:BOU-ATTN1",kind="email_bounce",severity="error",title="bounce",customer_id="CUS-ATTN1",outbox_id="EML-ATTN1")
            conn.commit()
        finally:
            conn.close()
        before=RE.attention_center(100)
        self.assertTrue(any(x["ref_id"]=="EML-ATTN1" and x.get("can_acknowledge") for x in before["items"]))
        result=RE.acknowledge_email_bounce_attention("EML-ATTN1")
        self.assertTrue(result["audit_preserved"])
        after=RE.attention_center(100)
        self.assertFalse(any(x["ref_id"]=="EML-ATTN1" for x in after["items"]))
        conn=db.get_conn()
        try:
            row=conn.execute("SELECT delivery_status,last_bounce_reason,needs_attention FROM email_outbox WHERE id='EML-ATTN1'").fetchone()
            notice=conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key='email-bounce:BOU-ATTN1'").fetchone()
            self.assertEqual(row["delivery_status"],"bounced")
            self.assertEqual(row["last_bounce_reason"],"5.1.1")
            self.assertEqual(row["needs_attention"],0)
            self.assertEqual(notice["is_resolved"],1)
        finally:
            conn.close()

    def test_attention_center_prioritizes_uncertain_send_before_failure_bounce_and_identity(self):
        import router_email as RE

        self._customer("CUS-PRI1", "Priority Queue", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-PRI1", "CUS-PRI1", "Buyer", whatsapp="+8613000000501")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("UPDATE contacts SET email=? WHERE id=?", ("p@example.com","CON-PRI1"))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-PRI1","CUS-PRI1","CON-PRI1","Buyer","8613000000501","x","2099-01-01 10:00","confirm_before_send","awaiting_confirmation","approved","h",1,"发送结果未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,content_hash,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-PRI1","CUS-PRI1","CON-PRI1","p@example.com","x","x","failed","approved","h",1,now,now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,body,match_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                ("WAI-PRI1","8613999999999","k-pri1","inbound","Please quote AO-1010 CIF Busan","unmatched",now,now))
            conn.commit()
        finally:
            conn.close()
        q=RE.attention_center(200)["items"]
        selected=[x for x in q if x["ref_id"] in {"WAO-PRI1","EML-PRI1","WAI-PRI1"}]
        self.assertEqual([x["ref_id"] for x in selected],["WAO-PRI1","EML-PRI1","WAI-PRI1"])
        self.assertEqual([x["priority"] for x in selected],[1,2,3])
        self.assertEqual(selected[2]["classification"],"suspected_customer_reply")
        self.assertEqual(selected[2]["priority_group"],"疑似客户回复：身份待确认")
        self.assertEqual(selected[0]["priority_group"],"高风险：可能重复发送/取消未确认")

    def test_p1_attention_issue_enters_today_workbench_idempotently_and_closes_on_recovery(self):
        import attention_task_sync as ATS
        import queries as Q

        self._customer("CUS-P1Q1", "P1 Queue", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P1Q1", "CUS-P1Q1", "Buyer", whatsapp="+8613000000601")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1Q1","CUS-P1Q1","CON-P1Q1","Buyer","8613000000601","x","2099-01-01 10:00","confirm_before_send","awaiting_confirmation","approved","h",1,"发送结果未确认",now,now))
            first=ATS.reconcile(conn); second=ATS.reconcile(conn); conn.commit()
            self.assertEqual(len(first["created"]),1); self.assertEqual(second["created"],[])
            tid=first["created"][0]
            task=conn.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone()
            self.assertEqual(task["is_send"],0); self.assertEqual(task["priority"],"A")
            self.assertEqual(task["task_type"],"transport_attention")
            self.assertEqual(task["rule_version"],"task-rule-v1")
            self.assertEqual(task["trigger_type"],"high_risk_transport")
            self.assertEqual(task["auto_policy"],"human_review")
            self.assertEqual(task["requires_approval"],1)
            wb=Q.workbench(conn,today=now[:10])
            visible={x["id"] for x in wb["due_today"]+wb["overdue"]+wb["reply_pending"]}
            self.assertNotIn(tid,visible)
            waiting_ids={x["id"] for x in wb["waiting"]}
            self.assertIn(tid,waiting_ids)
            import p1_verification_service as P1
            P1.record(conn,tid,conclusion="pending",bridge_state="awaiting_confirmation",note="checked bridge",checked_by="test")
            conn.commit()
            wb2=Q.workbench(conn,today=now[:10])
            item=next(x for x in wb2["waiting"] if x["id"]==tid)
            self.assertEqual(item["is_p1_attention"],1)
            self.assertEqual(item["p1_latest_conclusion"],"pending")
            self.assertEqual(item["p1_latest_checked_by"],"test")
            conn.execute("UPDATE whatsapp_outbox SET status='failed',needs_attention=0,error=NULL WHERE id='WAO-P1Q1'")
            done=ATS.reconcile(conn); conn.commit()
            self.assertEqual(done["closed"],[tid])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id=?",(tid,)).fetchone()["status"],"done")
        finally:
            conn.close()

    def test_p1_verification_records_structured_evidence_and_blocks_false_not_sent(self):
        import p1_verification_service as P1

        self._customer("CUS-P1V1", "P1 Verify", status="跟进中", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1V1","CUS-P1V1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：whatsapp:WAO-P1V1\n原因：发送结果未确认",now,now))
            item = P1.record(conn, "TSK-P1V1", conclusion="confirmed_sent", bridge_state="sent",
                             extension_status="sent", evidence={"checked":"bridge+extension"}, checked_by="test")
            conn.commit()
            self.assertEqual(item["conclusion"], "confirmed_sent")
            self.assertEqual(item["issue_key"], "whatsapp:WAO-P1V1")
            self.assertEqual(item["evidence"]["checked"], "bridge+extension")
            with self.assertRaises(P1.VerificationError):
                P1.record(conn, "TSK-P1V1", conclusion="confirmed_not_sent", extension_status="sent")
            with self.assertRaises(P1.VerificationError):
                P1.record(conn, "TSK-P1V1", conclusion="confirmed_not_sent")
            with self.assertRaises(P1.VerificationError):
                P1.record(conn, "TSK-P1V1", conclusion="conflict")
            hist = P1.history(conn, "TSK-P1V1")
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["id"], item["id"])
            task = conn.execute("SELECT is_send,status FROM tasks WHERE id='TSK-P1V1'").fetchone()
            self.assertEqual(task["is_send"], 0)
            self.assertEqual(task["status"], "open")
        finally:
            conn.close()

    def test_p1_probe_reads_whatsapp_transport_and_only_suggests_conclusion(self):
        import p1_probe_service as PP

        self._customer("CUS-P1P1", "P1 Probe", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P1P1", "CUS-P1P1", "Buyer", whatsapp="+8613000000701")
        conn = db.get_conn()
        original = PP.WSC.task_by_external
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1P1","CUS-P1P1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：whatsapp:WAO-P1P1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1P1","CUS-P1P1","CON-P1P1","Buyer","8613000000701","x","2099-01-01 10:00","confirm_before_send","awaiting_confirmation","approved","h","BR-P1P1","pending",1,now,now))
            conn.commit()
            PP.WSC.task_by_external = lambda external_id: {"id":"BR-P1P1","external_id":external_id,"state":"sent","extension_status":"sent"}
            p = PP.probe(conn,"TSK-P1P1")
            self.assertTrue(p["read_only"])
            self.assertEqual(p["suggested_conclusion"],"confirmed_sent")
            self.assertEqual(p["bridge_state"],"sent")
            self.assertEqual(p["extension_status"],"sent")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM p1_verifications WHERE task_id='TSK-P1P1'").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P1P1'").fetchone()["status"],"open")
        finally:
            PP.WSC.task_by_external = original
            conn.close()


    def test_p34_email_probe_uses_mcp_sent_mailbox_and_recipient_results(self):
        import p1_probe_service as PP

        self._customer("CUS-P34E1", "P34 Email Probe", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34E1", "CUS-P34E1", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        original = PP.EMC.job
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34E1","CUS-P34E1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：email:EML-P34E1\n原因：发送结果未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34E1","CUS-P34E1","CON-P34E1","buyer@example.com","x","x",
                 "failed","approved","h","h",1,"timeout after submit",now,now))
            conn.commit()
            PP.EMC.job = lambda ref: {
                "external_id":"EML-P34E1","request_hash":"h","status":"sent",
                "smtp_status":"partial","archive_status":"archived",
                "smtp_message_id":"<p34e1@example.test>",
                "sent_at":"2026-09-25 10:01:00",
                "recipient_results":[
                    {"address":"buyer@example.com","status":"accepted"},
                    {"address":"cc@example.com","status":"refused","smtp_code":550},
                ],
            }
            probe = PP.probe(conn,"TSK-P34E1")
            self.assertEqual(probe["delivery_conclusion"],"confirmed_sent")
            self.assertEqual(probe["suggested_conclusion"],"confirmed_sent")
            self.assertIn("mcp_sent_mailbox:archived",probe["strong_sent_evidence"])
            self.assertIn("mcp_recipient_accepted:buyer@example.com",probe["strong_sent_evidence"])
            self.assertEqual(probe["sent_mailbox_status"],"archived")
            self.assertEqual(probe["conflict_evidence"],[])
        finally:
            PP.EMC.job = original
            conn.close()

    def test_p34_auto_email_confirmed_sent_repairs_failed_without_resend(self):
        import p1_probe_service as PP
        import p1_auto_verification_service as P1AUTO

        self._customer("CUS-P34E2", "P34 Email Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34E2", "CUS-P34E2", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        original = PP.EMC.job
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34E2","CUS-P34E2","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：email:EML-P34E2\n风险类型：state_conflict_sent_vs_failed\n原因：未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34E2","CUS-P34E2","CON-P34E2","buyer@example.com","x","x",
                 "failed","approved","h2","h2",1,"timeout after submit",now,now))
            conn.commit()
            PP.EMC.job = lambda ref: {
                "external_id":"EML-P34E2","request_hash":"h2","status":"sent",
                "smtp_status":"sent","archive_status":"archived",
                "smtp_message_id":"<p34e2@example.test>",
                "sent_at":"2026-09-25 10:01:00",
                "recipient_results":[{"address":"buyer@example.com","status":"accepted"}],
            }
        finally:
            conn.close()

        try:
            result = P1AUTO.auto_verify_task("TSK-P34E2")
            self.assertEqual(result["action"],"closed_confirmed_sent")
            self.assertFalse(result["would_send"])
            self.assertFalse(result["would_retry"])
        finally:
            PP.EMC.job = original

        conn = db.get_conn()
        try:
            row = conn.execute("""SELECT status,needs_attention,crm_event_id,smtp_message_id
                                  FROM email_outbox WHERE id='EML-P34E2'""").fetchone()
            self.assertEqual(row["status"],"sent")
            self.assertEqual(row["needs_attention"],0)
            self.assertTrue(row["crm_event_id"])
            self.assertEqual(row["smtp_message_id"],"<p34e2@example.test>")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM events WHERE id=?",(row["crm_event_id"],)).fetchone()[0],
                1,
            )
            verification = conn.execute("""SELECT conclusion,checked_by FROM p1_verifications
                                           WHERE task_id='TSK-P34E2'
                                           ORDER BY checked_at DESC,id DESC LIMIT 1""").fetchone()
            self.assertEqual(verification["conclusion"],"confirmed_sent")
            self.assertEqual(verification["checked_by"],"p1_auto_verifier")
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34E2'").fetchone()["status"],"done")
        finally:
            conn.close()

    def test_p34_auto_email_confirmed_not_sent_only_opens_retry_review(self):
        import p1_probe_service as PP
        import p1_auto_verification_service as P1AUTO
        import p1_verification_service as P1

        self._customer("CUS-P34E3", "P34 Email Not Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34E3", "CUS-P34E3", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        original = PP.EMC.job
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34E3","CUS-P34E3","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：email:EML-P34E3\n原因：发送结果未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34E3","CUS-P34E3","CON-P34E3","buyer@example.com","x","x",
                 "failed","approved","h3","h3",1,"transport failed",now,now))
            conn.commit()
            PP.EMC.job = lambda ref: {
                "external_id":"EML-P34E3","request_hash":"h3","status":"failed",
                "smtp_status":"failed","archive_status":"not_attempted",
                "recipient_results":[],
                "error":"connection failed before SMTP acceptance",
            }
        finally:
            conn.close()

        try:
            result = P1AUTO.auto_verify_task("TSK-P34E3")
            self.assertEqual(result["action"],"verified_not_sent_retry_review_only")
            self.assertFalse(result["would_send"])
            self.assertFalse(result["would_reschedule"])
        finally:
            PP.EMC.job = original

        conn = db.get_conn()
        try:
            verification = conn.execute("""SELECT conclusion FROM p1_verifications
                                           WHERE task_id='TSK-P34E3'
                                           ORDER BY checked_at DESC,id DESC LIMIT 1""").fetchone()
            self.assertEqual(verification["conclusion"],"confirmed_not_sent")
            disposition = P1.disposition(conn,"TSK-P34E3")
            self.assertEqual(disposition["action"],"retry_review")
            self.assertTrue(disposition["can_enter_retry_review"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34E3'").fetchone()["status"],"open")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],0)
        finally:
            conn.close()

    def test_p34_auto_whatsapp_sent_closes_and_failed_only_verifies_not_sent(self):
        import p1_probe_service as PP
        import p1_auto_verification_service as P1AUTO
        import p1_verification_service as P1

        self._customer("CUS-P34W1", "P34 WA Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34W1", "CUS-P34W1", "Buyer", whatsapp="+15550123456")
        conn = db.get_conn()
        original = PP.WSC.task_by_external
        try:
            now = db.now_str()
            for tid,wid,state in (
                ("TSK-P34W1","WAO-P34W1","awaiting_confirmation"),
                ("TSK-P34W2","WAO-P34W2","failed"),
            ):
                conn.execute("""INSERT INTO tasks
                    (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                    VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                    (tid,"CUS-P34W1","核验","2026-09-25 10:00",
                     f"【系统高风险异常待处理】\n异常键：whatsapp:{wid}\n原因：发送结果未确认",now,now))
                conn.execute("""INSERT INTO whatsapp_outbox
                    (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,
                     mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,
                     bridge_request_hash,extension_status,needs_attention,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (wid,"CUS-P34W1","CON-P34W1","Buyer","15550123456","hello",
                     "2026-09-25 10:00","confirm_before_send",state,"approved",
                     wid+"-hash",wid+"-hash",wid.replace("WAO","BR"),wid+"-hash",
                     "pending" if state=="awaiting_confirmation" else "failed",1,now,now))
            conn.commit()
        finally:
            conn.close()

        try:
            def lookup(external_id):
                if external_id == "WAO-P34W1":
                    return {
                        "id":"BR-P34W1","external_id":external_id,
                        "request_hash":"WAO-P34W1-hash",
                        "state":"sent","extension_status":"sent",
                        "executed_at":1790311260000,
                    }
                return {
                    "id":"BR-P34W2","external_id":external_id,
                    "request_hash":"WAO-P34W2-hash",
                    "state":"failed","extension_status":"failed",
                    "error":"extension failed before send",
                }
            PP.WSC.task_by_external = lookup
            sent = P1AUTO.auto_verify_task("TSK-P34W1")
            failed = P1AUTO.auto_verify_task("TSK-P34W2")
            self.assertEqual(sent["action"],"closed_confirmed_sent")
            self.assertEqual(failed["action"],"verified_not_sent_retry_review_only")
        finally:
            PP.WSC.task_by_external = original

        conn = db.get_conn()
        try:
            sent_row = conn.execute("SELECT status,sent_event_id FROM whatsapp_outbox WHERE id='WAO-P34W1'").fetchone()
            self.assertEqual(sent_row["status"],"sent")
            self.assertTrue(sent_row["sent_event_id"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34W1'").fetchone()["status"],"done")
            failed_row = conn.execute("SELECT status,sent_event_id FROM whatsapp_outbox WHERE id='WAO-P34W2'").fetchone()
            self.assertEqual(failed_row["status"],"failed")
            self.assertIsNone(failed_row["sent_event_id"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34W2'").fetchone()["status"],"open")
            self.assertEqual(P1.disposition(conn,"TSK-P34W2")["action"],"retry_review")
        finally:
            conn.close()


    def test_p34_uncertain_probe_is_fail_closed_and_idempotent(self):
        import p1_probe_service as PP
        import p1_auto_verification_service as P1AUTO

        self._customer("CUS-P34U1", "P34 Uncertain", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34U1", "CUS-P34U1", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        original = PP.EMC.job
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34U1","CUS-P34U1","核验","2026-09-25 10:00",
                 "【系统高风险异常待处理】\n异常键：email:EML-P34U1\n原因：发送结果未确认",
                 now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34U1","CUS-P34U1","CON-P34U1","buyer@example.com","x","x",
                 "failed","approved","hu","hu",1,"Email MCP timeout",now,now))
            conn.commit()
        finally:
            conn.close()

        def unavailable(ref):
            raise PP.EMC.EmailMCPError("bridge unavailable")
        PP.EMC.job = unavailable
        try:
            first = P1AUTO.auto_verify_task("TSK-P34U1")
            second = P1AUTO.auto_verify_task("TSK-P34U1")
            self.assertEqual(first["delivery_conclusion"],"uncertain")
            self.assertEqual(first["action"],"kept_open_uncertain")
            self.assertFalse(first["would_send"])
            self.assertFalse(first["would_retry"])
            self.assertFalse(first["would_reschedule"])
            self.assertEqual(second["action"],"kept_open_uncertain")
        finally:
            PP.EMC.job = original

        conn = db.get_conn()
        try:
            self.assertEqual(
                conn.execute("""SELECT COUNT(*) FROM p1_verifications
                                WHERE task_id='TSK-P34U1'""").fetchone()[0],
                1,
            )
            verification = conn.execute("""SELECT conclusion,checked_by,evidence_json
                                           FROM p1_verifications
                                           WHERE task_id='TSK-P34U1'""").fetchone()
            self.assertEqual(verification["conclusion"],"pending")
            self.assertEqual(verification["checked_by"],"p1_auto_verifier")
            self.assertIn("bridge unavailable",verification["evidence_json"])
            row = conn.execute("""SELECT status,needs_attention,sent_at,crm_event_id
                                  FROM email_outbox WHERE id='EML-P34U1'""").fetchone()
            self.assertEqual(row["status"],"failed")
            self.assertEqual(row["needs_attention"],1)
            self.assertIsNone(row["sent_at"])
            self.assertIsNone(row["crm_event_id"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],0)
            self.assertEqual(
                conn.execute("SELECT status FROM tasks WHERE id='TSK-P34U1'").fetchone()["status"],
                "open",
            )
        finally:
            conn.close()


    def test_p34_user_confirms_email_not_sent_without_mutating_or_retrying(self):
        import p1_user_resolution_service as PUR
        import p1_verification_service as P1

        self._customer("CUS-P34UN1", "P34 User Not Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34UN1", "CUS-P34UN1", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34UN1","CUS-P34UN1","核验","2026-09-25 10:00",
                 "【系统高风险异常待处理】\n异常键：email:EML-P34UN1\n原因：发送结果未确认",
                 now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34UN1","CUS-P34UN1","CON-P34UN1","buyer@example.com","x","x",
                 "failed","approved","h-un1","h-un1",1,"transport uncertain",now,now))
            P1.record(conn,"TSK-P34UN1",conclusion="pending",
                      evidence={"source":"p1_auto_verifier"},note="自动核验仍不确定",
                      checked_by="p1_auto_verifier")
            conn.commit()
        finally:
            conn.close()

        result = PUR.resolve(
            "TSK-P34UN1", outcome="not_sent",
            note="人工核对服务端与已发送箱，确认本次未发出", actor="web",
        )
        self.assertFalse(result["outbox_mutated"])
        self.assertFalse(result["retry_executed"])
        self.assertFalse(result["send_executed"])
        self.assertEqual(result["disposition"]["action"],"retry_review")

        conn = db.get_conn()
        try:
            row = conn.execute("""SELECT status,needs_attention,crm_event_id,sent_at
                                  FROM email_outbox WHERE id='EML-P34UN1'""").fetchone()
            self.assertEqual(row["status"],"failed")
            self.assertEqual(row["needs_attention"],1)
            self.assertIsNone(row["crm_event_id"])
            self.assertIsNone(row["sent_at"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34UN1'").fetchone()["status"],"open")
            vr = conn.execute("""SELECT conclusion,checked_by,evidence_json FROM p1_verifications
                                 WHERE task_id='TSK-P34UN1' ORDER BY checked_at DESC,id DESC LIMIT 1""").fetchone()
            self.assertEqual(vr["conclusion"],"confirmed_not_sent")
            self.assertEqual(vr["checked_by"],"web")
            self.assertIn('"source": "p1_user_confirmation"',vr["evidence_json"])
        finally:
            conn.close()

    def test_p34_user_confirms_email_sent_closes_without_touching_smtp_evidence(self):
        import p1_user_resolution_service as PUR
        import p1_verification_service as P1

        self._customer("CUS-P34US1", "P34 User Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34US1", "CUS-P34US1", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34US1","CUS-P34US1","核验","2026-09-25 10:00",
                 "【系统高风险异常待处理】\n异常键：email:EML-P34US1\n原因：发送结果未确认",
                 now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,smtp_status,archive_status,
                 created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34US1","CUS-P34US1","CON-P34US1","buyer@example.com","x","x",
                 "failed","approved","h-us1","h-us1",1,"timeout after submit",None,None,now,now))
            P1.record(conn,"TSK-P34US1",conclusion="pending",
                      evidence={"source":"p1_auto_verifier"},note="自动核验仍不确定",
                      checked_by="p1_auto_verifier")
            conn.commit()
        finally:
            conn.close()

        result = PUR.resolve(
            "TSK-P34US1", outcome="sent", sent_at="2026-09-25 10:15",
            note="人工在 Sent 中确认真实发出", actor="web",
        )
        self.assertTrue(result["outbox_mutated"])
        self.assertFalse(result["send_executed"])
        self.assertEqual(result["status"],"sent")

        conn = db.get_conn()
        try:
            row = conn.execute("""SELECT status,needs_attention,crm_event_id,sent_at,smtp_status,archive_status,delivery_status
                                  FROM email_outbox WHERE id='EML-P34US1'""").fetchone()
            self.assertEqual(row["status"],"sent")
            self.assertEqual(row["needs_attention"],0)
            self.assertEqual(row["sent_at"],"2026-09-25 10:15:00")
            self.assertTrue(row["crm_event_id"])
            self.assertIsNone(row["smtp_status"])
            self.assertIsNone(row["archive_status"])
            self.assertEqual(row["delivery_status"],"manual_confirmed_sent")
            event = conn.execute("SELECT source,outcome FROM events WHERE id=?",(row["crm_event_id"],)).fetchone()
            self.assertEqual(event["source"],"P1 用户确认 Email 已发送回写")
            self.assertIn("人工核对",event["outcome"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34US1'").fetchone()["status"],"done")
            vr = conn.execute("""SELECT conclusion,checked_by,evidence_json FROM p1_verifications
                                 WHERE task_id='TSK-P34US1' ORDER BY checked_at DESC,id DESC LIMIT 1""").fetchone()
            self.assertEqual(vr["conclusion"],"confirmed_sent")
            self.assertEqual(vr["checked_by"],"web")
            self.assertIn('"outcome": "sent"',vr["evidence_json"])
        finally:
            conn.close()

    def test_p34_user_not_sent_rejected_when_local_sent_evidence_exists(self):
        import p1_user_resolution_service as PUR
        import p1_verification_service as P1

        self._customer("CUS-P34GR1", "P34 Guard Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34GR1", "CUS-P34GR1", "Buyer", whatsapp="+15550123001")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34GR1","CUS-P34GR1","核验","2026-09-25 10:00",
                 "【系统高风险异常待处理】\n异常键：whatsapp:WAO-P34GR1\n原因：状态冲突",
                 now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,
                 extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P34GR1","CUS-P34GR1","CON-P34GR1","Buyer","15550123001","hello",
                 "2026-09-25 10:00","confirm_before_send","failed","approved",
                 "h-gr1","h-gr1","BR-P34GR1","sent",1,now,now))
            P1.record(conn,"TSK-P34GR1",conclusion="conflict",
                      evidence={"source":"p1_auto_verifier","strong_sent_evidence":["extension_status:sent"]},
                      note="sent 与 failed 冲突",checked_by="p1_auto_verifier")
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(PUR.P1UserResolutionError) as ctx:
            PUR.resolve("TSK-P34GR1",outcome="not_sent",note="误操作",actor="web")
        self.assertIn("发送成功证据",str(ctx.exception))
        conn = db.get_conn()
        try:
            latest = conn.execute("""SELECT conclusion FROM p1_verifications
                                     WHERE task_id='TSK-P34GR1'
                                     ORDER BY checked_at DESC,id DESC LIMIT 1""").fetchone()
            self.assertEqual(latest["conclusion"],"conflict")
            self.assertEqual(conn.execute("SELECT status FROM whatsapp_outbox WHERE id='WAO-P34GR1'").fetchone()["status"],"failed")
        finally:
            conn.close()

    def test_p34_user_confirms_whatsapp_sent_via_unified_p1_resolution(self):
        import p1_user_resolution_service as PUR
        import p1_verification_service as P1

        self._customer("CUS-P34WS1", "P34 WA User Sent", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34WS1", "CUS-P34WS1", "Buyer", whatsapp="+15550123002")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34WS1","CUS-P34WS1","核验","2026-09-25 10:00",
                 "【系统高风险异常待处理】\n异常键：whatsapp:WAO-P34WS1\n原因：发送结果未确认",
                 now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,
                 extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P34WS1","CUS-P34WS1","CON-P34WS1","Buyer","15550123002","hello",
                 "2026-09-25 10:00","confirm_before_send","awaiting_confirmation","approved",
                 "h-ws1","h-ws1","BR-P34WS1","pending",1,now,now))
            P1.record(conn,"TSK-P34WS1",conclusion="pending",
                      evidence={"source":"p1_auto_verifier"},note="仍不确定",
                      checked_by="p1_auto_verifier")
            conn.commit()
        finally:
            conn.close()

        result = PUR.resolve(
            "TSK-P34WS1", outcome="sent", sent_at="2026-09-25 10:20",
            note="人工在 WhatsApp Web 中看到 outbound", actor="web",
        )
        self.assertEqual(result["status"],"sent")
        self.assertFalse(result["send_executed"])
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT status,sent_event_id,extension_status FROM whatsapp_outbox WHERE id='WAO-P34WS1'").fetchone()
            self.assertEqual(row["status"],"sent")
            self.assertTrue(row["sent_event_id"])
            self.assertEqual(row["extension_status"],"pending")
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P34WS1'").fetchone()["status"],"done")
            vr = conn.execute("""SELECT conclusion,checked_by,evidence_json FROM p1_verifications
                                 WHERE task_id='TSK-P34WS1' ORDER BY checked_at DESC,id DESC LIMIT 1""").fetchone()
            self.assertEqual(vr["conclusion"],"confirmed_sent")
            self.assertEqual(vr["checked_by"],"web")
            self.assertIn('"source": "p1_user_confirmation"',vr["evidence_json"])
        finally:
            conn.close()

    def test_p34_attention_marks_pending_p1_as_user_confirmation_required(self):
        import p1_verification_service as P1
        import router_email as RE

        self._customer("CUS-P34AL1", "P34 Alert", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P34AL1", "CUS-P34AL1", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'waiting','A',?,'open',?,?,0)""",
                ("TSK-P34AL1","CUS-P34AL1","核验","2026-09-25 10:00",
                 "【系统高风险异常待处理】\n异常键：email:EML-P34AL1\n原因：发送结果未确认",
                 now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P34AL1","CUS-P34AL1","CON-P34AL1","buyer@example.com","x","x",
                 "failed","approved","h-al1","h-al1",1,"transport unknown",now,now))
            P1.record(conn,"TSK-P34AL1",conclusion="pending",
                      evidence={"source":"p1_auto_verifier","transport_error":"bridge unavailable"},
                      note="自动核验仍不确定",checked_by="p1_auto_verifier")
            conn.commit()
        finally:
            conn.close()

        item = next(x for x in RE.attention_center(limit=500)["items"] if x["ref_id"]=="EML-P34AL1")
        self.assertTrue(item["requires_user_confirmation"])
        self.assertEqual(item["user_confirmation_options"],["sent","not_sent"])
        self.assertEqual(item["priority"],1)
        self.assertEqual(item["priority_group"],"高风险：需要用户确认发送结果")
        self.assertEqual(item["title"],"P1 发送状态需要用户确认")
        self.assertIn("确认",item["next_step"])


    def test_p35_ai_retry_success_resolves_notification_idempotently(self):
        import notification_recovery_service as NRS
        import notification_service as NS

        self._customer("CUS-NR-AI1", "Notification AI Recovery", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-NR-AI1", "CUS-NR-AI1", "Buyer", email="buyer@example.com")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'follow_up','B','followup','open',?,?,1)""",
                ("TSK-NR-AI1","CUS-NR-AI1","跟进","2026-10-01 10:00",now,now))
            NS.upsert_notification(
                conn,
                dedupe_key="email-followup-ai:TSK-NR-AI1",
                kind="agent_ai_failure",severity="error",
                title="AI failed",customer_id="CUS-NR-AI1",
            )
            conn.execute("""INSERT INTO email_followup_generation
                (id,task_id,customer_id,contact_id,provider,model,prompt_version,input_hash,
                 status,focus_products_json,unsupported_products_json,risk_flags_json,
                 created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,'[]','[]','[]',?,?)""",
                ("EFG-NR-AI1","TSK-NR-AI1","CUS-NR-AI1","CON-NR-AI1",
                 "codex","model","p1","hash","failed",now,now))
            conn.commit()
        finally:
            conn.close()

        dry1 = NRS.reconcile(dry_run=True)
        ai1 = next(x for x in dry1["items"] if x["dedupe_key"]=="email-followup-ai:TSK-NR-AI1")
        self.assertFalse(ai1["should_resolve"])
        self.assertEqual(ai1["reason"],"email_followup_ai_not_recovered")

        conn = db.get_conn()
        try:
            conn.execute("""UPDATE email_followup_generation
                            SET status='generated',error=NULL,updated_at=?
                            WHERE id='EFG-NR-AI1'""",(db.now_str(),))
            conn.commit()
        finally:
            conn.close()

        dry2 = NRS.reconcile(dry_run=True)
        ai2 = next(x for x in dry2["items"] if x["dedupe_key"]=="email-followup-ai:TSK-NR-AI1")
        self.assertTrue(ai2["should_resolve"])
        self.assertEqual(ai2["reason"],"email_followup_ai_recovered")
        applied = NRS.reconcile(dry_run=False)
        self.assertEqual(applied["resolved_count"],1)
        again = NRS.reconcile(dry_run=False)
        self.assertEqual(again["resolved_count"],0)

        conn = db.get_conn()
        try:
            notice = conn.execute("""SELECT is_resolved,resolved_at FROM crm_notifications
                                     WHERE dedupe_key='email-followup-ai:TSK-NR-AI1'""").fetchone()
            self.assertEqual(notice["is_resolved"],1)
            self.assertTrue(notice["resolved_at"])
            audit = conn.execute("""SELECT reason,actor FROM change_log
                                    WHERE entity='crm_notifications'
                                      AND field='is_resolved' ORDER BY changed_at DESC LIMIT 1""").fetchone()
            self.assertIn("email_followup_ai_recovered",audit["reason"])
            self.assertEqual(audit["actor"],"notification_recovery")
        finally:
            conn.close()

    def test_p35_bounce_notification_waits_for_real_recovery_outbox(self):
        import notification_recovery_service as NRS
        import notification_service as NS

        self._customer("CUS-NR-B1", "Notification Bounce Recovery", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-NR-BAD", "CUS-NR-B1", "Bad", email="bad@example.com")
        self._contact("CON-NR-GOOD", "CUS-NR-B1", "Good", email="good@example.com")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO email_bounces
                (id,imap_folder,imap_uidvalidity,imap_uid,recipient,customer_id,contact_id,
                 fallback_contact_id,match_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("BNC-NR-B1","INBOX","1","901","bad@example.com","CUS-NR-B1","CON-NR-BAD",
                 "CON-NR-GOOD","applied",now,now))
            NS.upsert_notification(
                conn,dedupe_key="email-bounce:BNC-NR-B1",kind="email_bounce",
                severity="error",title="bounce",customer_id="CUS-NR-B1",
                bounce_id="BNC-NR-B1",
            )
            conn.commit()
        finally:
            conn.close()

        dry1 = NRS.reconcile(dry_run=True)
        item1 = next(x for x in dry1["items"] if x["dedupe_key"]=="email-bounce:BNC-NR-B1")
        self.assertFalse(item1["should_resolve"])
        self.assertEqual(item1["reason"],"bounce_recovery_not_completed")

        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send,
                 task_type,auto_policy,processing_state)
                VALUES(?,?,?,?, 'follow_up','B',?,'open',?,?,1,'bounce_recovery','prepare_referral','idle')""",
                ("TSK-NR-B1","CUS-NR-B1","退信恢复: 通过 email 向备用联系人转介","2026-10-01 10:00",
                 "【Agent退信恢复】\n来源退信：BNC-NR-B1\n备用联系人：CON-NR-GOOD / good@example.com（已核验可发）",
                 now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,task_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-NR-B1","CUS-NR-B1","CON-NR-GOOD","TSK-NR-B1","good@example.com",
                 "Referral","hello","awaiting_approval","awaiting_approval","h-nr-b1",0,now,now))
            conn.commit()
        finally:
            conn.close()

        dry2 = NRS.reconcile(dry_run=True)
        item2 = next(x for x in dry2["items"] if x["dedupe_key"]=="email-bounce:BNC-NR-B1")
        self.assertTrue(item2["should_resolve"])
        self.assertEqual(item2["reason"],"bounce_recovery_outbox_prepared")
        self.assertEqual(item2["evidence"]["recovery"]["outbox_id"],"EML-NR-B1")
        applied = NRS.reconcile(dry_run=False)
        self.assertEqual(applied["resolved_count"],1)

    def test_p35_stale_cancel_and_delivery_recovery_resolve_but_active_partial_stays(self):
        import notification_recovery_service as NRS
        import notification_service as NS

        self._customer("CUS-NR-S1", "Notification State Recovery", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-NR-S1", "CUS-NR-S1", "Buyer", email="buyer@example.com", whatsapp="+15550129991")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,
                 status,approval_status,content_hash,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-NR-S1","CUS-NR-S1","CON-NR-S1","Buyer","15550129991","old",
                 "2026-10-01 10:00","confirm_before_send","cancelled","revoked","h-wa",0,now,now))
            NS.upsert_notification(
                conn,dedupe_key="stale-reply-draft:WhatsApp:WAO-NR-S1:EVT-NEW",
                kind="stale_reply_draft",severity="warning",title="stale",customer_id="CUS-NR-S1",
            )
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,needs_attention,delivery_status,smtp_status,archive_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-NR-OK","CUS-NR-S1","CON-NR-S1","buyer@example.com","ok","x","sent","approved",
                 "h-ok",0,"smtp_accepted_all","sent","archived",now,now))
            NS.upsert_notification(
                conn,dedupe_key="email-smtp-partial:EML-NR-OK",
                kind="email_delivery",severity="error",title="old partial",
                customer_id="CUS-NR-S1",outbox_id="EML-NR-OK",
            )
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,contact_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,needs_attention,delivery_status,smtp_status,archive_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-NR-PART","CUS-NR-S1","CON-NR-S1","buyer@example.com","partial","x","sent","approved",
                 "h-part",1,"partial_smtp_refusal","partial","archived",now,now))
            NS.upsert_notification(
                conn,dedupe_key="email-smtp-partial:EML-NR-PART",
                kind="email_delivery",severity="error",title="partial active",
                customer_id="CUS-NR-S1",outbox_id="EML-NR-PART",
            )
            conn.commit()
        finally:
            conn.close()

        dry = NRS.reconcile(dry_run=True)
        by_key = {x["dedupe_key"]:x for x in dry["items"]}
        self.assertTrue(by_key["stale-reply-draft:WhatsApp:WAO-NR-S1:EVT-NEW"]["should_resolve"])
        self.assertTrue(by_key["email-smtp-partial:EML-NR-OK"]["should_resolve"])
        self.assertFalse(by_key["email-smtp-partial:EML-NR-PART"]["should_resolve"])
        self.assertEqual(by_key["email-smtp-partial:EML-NR-PART"]["reason"],"email_delivery_issue_still_active")
        applied = NRS.reconcile(dry_run=False)
        self.assertEqual(applied["resolved_count"],2)

        conn = db.get_conn()
        try:
            states = {
                r["dedupe_key"]:r["is_resolved"]
                for r in conn.execute("SELECT dedupe_key,is_resolved FROM crm_notifications")
            }
            self.assertEqual(states["stale-reply-draft:WhatsApp:WAO-NR-S1:EVT-NEW"],1)
            self.assertEqual(states["email-smtp-partial:EML-NR-OK"],1)
            self.assertEqual(states["email-smtp-partial:EML-NR-PART"],0)
        finally:
            conn.close()

    def test_p35_unparsed_requires_durable_final_classification_and_legacy_orphan_stays(self):
        import notification_recovery_service as NRS
        import notification_service as NS

        conn = db.get_conn()
        try:
            now = db.now_str()
            NS.upsert_notification(
                conn,dedupe_key="email-bounce-unparsed:INBOX:1:700",
                kind="email_bounce_unparsed",severity="warning",title="retry",body="x",
            )
            NS.upsert_notification(
                conn,dedupe_key="email-bounce-unparsed:INBOX:1:701",
                kind="email_bounce_unparsed",severity="warning",title="legacy orphan",body="x",
            )
            conn.execute("""INSERT INTO email_bounce_unparsed
                (id,imap_folder,imap_uidvalidity,imap_uid,state,retry_count,max_retries,
                 evidence_json,final_classification,final_rule_version,applied_bounce_ids_json,
                 created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EBU-NR-700","INBOX","1","700","classified_unknown",3,3,
                 "{}","unknown","rule","[]",now,now))
            conn.commit()
        finally:
            conn.close()

        dry1=NRS.reconcile(dry_run=True)
        by_key={x["dedupe_key"]:x for x in dry1["items"]}
        self.assertFalse(by_key["email-bounce-unparsed:INBOX:1:700"]["should_resolve"])
        self.assertEqual(by_key["email-bounce-unparsed:INBOX:1:700"]["reason"],"unparsed_still_pending_or_unknown")
        self.assertFalse(by_key["email-bounce-unparsed:INBOX:1:701"]["should_resolve"])
        self.assertEqual(by_key["email-bounce-unparsed:INBOX:1:701"]["reason"],"legacy_unparsed_notice_without_recovery_state")

        conn=db.get_conn()
        try:
            conn.execute("""UPDATE email_bounce_unparsed
                            SET state='classified_temporary',final_classification='temporary',updated_at=?
                            WHERE id='EBU-NR-700'""",(db.now_str(),))
            conn.commit()
        finally:
            conn.close()
        dry2=NRS.reconcile(dry_run=True)
        by_key={x["dedupe_key"]:x for x in dry2["items"]}
        self.assertTrue(by_key["email-bounce-unparsed:INBOX:1:700"]["should_resolve"])
        self.assertFalse(by_key["email-bounce-unparsed:INBOX:1:701"]["should_resolve"])
        NRS.reconcile(dry_run=False)
        conn=db.get_conn()
        try:
            rows={r["dedupe_key"]:r["is_resolved"] for r in conn.execute("SELECT dedupe_key,is_resolved FROM crm_notifications")}
            self.assertEqual(rows["email-bounce-unparsed:INBOX:1:700"],1)
            self.assertEqual(rows["email-bounce-unparsed:INBOX:1:701"],0)
        finally:
            conn.close()

    def test_p35_whatsapp_identity_notification_resolves_only_after_match(self):
        import notification_recovery_service as NRS
        import notification_service as NS

        self._customer("CUS-NR-WAI", "Notification WA Identity", status="跟进中", tz="Asia/Shanghai")
        self.histories["15550129992"] = {"messages": [
            {"direction":"inbound","messageKey":"nrwai1","timestamp":"2026-10-01 09:00:00",
             "type":"text","text":"Please quote AO-1010 CIF Busan."},
        ]}
        W.import_inbound("15550129992")
        conn=db.get_conn()
        try:
            inbound=conn.execute("SELECT id FROM whatsapp_inbound WHERE message_key='nrwai1'").fetchone()["id"]
            NS.upsert_notification(
                conn,dedupe_key=f"whatsapp-identity:{inbound}",
                kind="whatsapp_unmatched",severity="warning",title="identity",
            )
            conn.commit()
        finally:
            conn.close()

        dry1=NRS.reconcile(dry_run=True)
        item1=next(x for x in dry1["items"] if x["kind"]=="whatsapp_unmatched")
        self.assertFalse(item1["should_resolve"])

        self._contact("CON-NR-WAI", "CUS-NR-WAI", "Buyer", whatsapp="+15550129992")
        conn=db.get_conn()
        try:
            conn.execute("""UPDATE whatsapp_inbound
                            SET match_status='matched',customer_id='CUS-NR-WAI',contact_id='CON-NR-WAI'
                            WHERE id=?""",(inbound,))
            conn.commit()
        finally:
            conn.close()
        dry2=NRS.reconcile(dry_run=True)
        item2=next(x for x in dry2["items"] if x["kind"]=="whatsapp_unmatched")
        self.assertTrue(item2["should_resolve"])
        self.assertEqual(item2["reason"],"whatsapp_identity_matched")
        NRS.reconcile(dry_run=False)
        conn=db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT is_resolved FROM crm_notifications WHERE kind='whatsapp_unmatched'").fetchone()["is_resolved"],1)
        finally:
            conn.close()

    def test_p1_disposition_is_read_only_and_only_opens_retry_review_when_safe(self):
        import p1_verification_service as P1

        self._customer("CUS-P1D1", "P1 Disposition", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P1D1", "CUS-P1D1", "Buyer", whatsapp="+8613000000801")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1D1","CUS-P1D1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：whatsapp:WAO-P1D1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1D1","CUS-P1D1","CON-P1D1","Buyer","8613000000801","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","h","BR-P1D1","failed",1,now,now))
            P1.record(conn,"TSK-P1D1",conclusion="confirmed_not_sent",bridge_state="failed",note="Bridge confirmed failure",checked_by="test")
            conn.commit()
            before = dict(conn.execute("SELECT status,approval_status,needs_attention FROM whatsapp_outbox WHERE id='WAO-P1D1'").fetchone())
            d = P1.disposition(conn,"TSK-P1D1")
            after = dict(conn.execute("SELECT status,approval_status,needs_attention FROM whatsapp_outbox WHERE id='WAO-P1D1'").fetchone())
            self.assertEqual(d["action"],"retry_review")
            self.assertTrue(d["can_enter_retry_review"])
            self.assertEqual(before,after)
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P1D1'").fetchone()["status"],"open")
            conn.execute("UPDATE whatsapp_outbox SET approved_content_hash='old' WHERE id='WAO-P1D1'")
            conn.commit()
            d2 = P1.disposition(conn,"TSK-P1D1")
            self.assertEqual(d2["action"],"reapprove_required")
            self.assertFalse(d2["can_enter_retry_review"])
        finally:
            conn.close()

    def test_p1_retry_provenance_is_revalidated_and_audited_on_whatsapp_reschedule(self):
        import p1_verification_service as P1
        import router_whatsapp as RW
        from fastapi import HTTPException

        self._customer("CUS-P1R1", "P1 Retry Audit", status="跟进中", tz="Asia/Shanghai")
        self._contact("CON-P1R1", "CUS-P1R1", "Buyer", whatsapp="+8613000000901")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1R1","CUS-P1R1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：whatsapp:WAO-P1R1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1R1","CUS-P1R1","CON-P1R1","Buyer","8613000000901","x","2099-01-01 10:00","confirm_before_send","failed","approved","tmp","tmp","BR-P1R1","failed",1,now,now))
            wa = dict(conn.execute("SELECT * FROM whatsapp_outbox WHERE id='WAO-P1R1'").fetchone())
            current_hash = RW.WOS.content_hash(wa)
            conn.execute("UPDATE whatsapp_outbox SET content_hash=?,approved_content_hash=? WHERE id='WAO-P1R1'", (current_hash,current_hash))
            vr = P1.record(conn,"TSK-P1R1",conclusion="confirmed_not_sent",bridge_state="failed",note="Bridge failed, no sent evidence",checked_by="test")
            conn.commit()
        finally:
            conn.close()

        original = RW.WSC.retry_task
        calls = []
        try:
            RW.WSC.retry_task = lambda **kw: calls.append(kw) or {"ok":True,"state":"pending","id":"BR-P1R1"}
            result = RW.reschedule_whatsapp_outbox("WAO-P1R1", RW.WhatsAppRescheduleIn(
                expected_content_hash=current_hash, send_at_beijing="2099-01-02 10:00",
                p1_task_id="TSK-P1R1", p1_verification_id=vr["id"],
            ))
            self.assertTrue(result["ok"])
            self.assertEqual(len(calls),1)
        finally:
            RW.WSC.retry_task = original

        conn = db.get_conn()
        try:
            row = conn.execute("SELECT status FROM whatsapp_outbox WHERE id='WAO-P1R1'").fetchone()
            self.assertEqual(row["status"],"scheduled")
            audit = conn.execute("""SELECT new_value,reason FROM change_log
                                  WHERE entity='whatsapp_outbox' AND entity_id='WAO-P1R1'
                                    AND field='p1_retry_provenance' ORDER BY id DESC LIMIT 1""").fetchone()
            self.assertIsNotNone(audit)
            self.assertEqual(audit["new_value"], f"TSK-P1R1|{vr['id']}")
            self.assertIn("confirmed_not_sent", audit["reason"])
            self.assertIn("whatsapp:WAO-P1R1", audit["reason"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P1R1'").fetchone()["status"],"open")
            import attention_task_sync as ATS
            keep = ATS.reconcile(conn)
            conn.commit()
            self.assertNotIn("TSK-P1R1", keep["closed"])
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P1R1'").fetchone()["status"],"open")
        finally:
            conn.close()

        import whatsapp_result_sync as WRS
        old_lookup = WRS.WSC.task_by_external
        try:
            WRS.WSC.task_by_external = lambda external_id: {
                "id":"BR-P1R1","external_id":external_id,"state":"done",
                "extension_status":"sent","extension_task_id":"EXT-P1R1","executed_at":4102442400000,
            }
            synced = WRS.sync_one("WAO-P1R1")
            self.assertEqual(synced["status"],"sent")
            self.assertTrue((synced.get("p1_retry") or {}).get("closed"))
        finally:
            WRS.WSC.task_by_external = old_lookup

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P1R1'").fetchone()["status"],"done")
            final = conn.execute("""SELECT new_value,reason FROM change_log
                                  WHERE entity='whatsapp_outbox' AND entity_id='WAO-P1R1'
                                    AND field='p1_retry_final_result' ORDER BY id DESC LIMIT 1""").fetchone()
            self.assertIsNotNone(final)
            self.assertTrue(final["new_value"].startswith("sent|"))
            self.assertIn("TSK-P1R1", final["reason"])
            self.assertIn(vr["id"], final["reason"])
        finally:
            conn.close()

        with self.assertRaises(HTTPException) as ctx:
            RW.reschedule_whatsapp_outbox("WAO-P1R1", RW.WhatsAppRescheduleIn(
                expected_content_hash=current_hash, send_at_beijing="2099-01-03 10:00",
                p1_task_id="TSK-P1R1", p1_verification_id=vr["id"],
            ))
        self.assertEqual(ctx.exception.status_code,409)

    def test_p1_chain_visualization_reports_waiting_then_completed_sent(self):
        import p1_verification_service as P1
        import p1_retry_lifecycle as PRL
        import services as SV

        self._customer("CUS-P1C1", "P1 Chain", status="跟进中", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1C1","CUS-P1C1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：email:EML-P1C1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,approved_content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P1C1","CUS-P1C1","x@example.com","x","x","scheduled","approved","h","h",now,now))
            vr=P1.record(conn,"TSK-P1C1",conclusion="confirmed_not_sent",email_mcp_state="not_found",note="not found",checked_by="test")
            SV.log_change(conn,"email_outbox","EML-P1C1","p1_retry_provenance",None,f"TSK-P1C1|{vr['id']}",reason="test provenance",actor="test")
            conn.commit()
            waiting=PRL.chain(conn,"TSK-P1C1")
            self.assertEqual(waiting["phase"],"waiting_result")
            self.assertEqual(waiting["provenance"]["verification_id"],vr["id"])
            result=PRL.apply_final_result(conn,source_kind="email",source_ref_id="EML-P1C1",status="sent",event_id=None,evidence="smtp sent")
            conn.commit()
            self.assertTrue(result["closed"])
            done=PRL.chain(conn,"TSK-P1C1")
            self.assertEqual(done["phase"],"completed_sent")
            self.assertEqual(done["task_status"],"done")
            self.assertEqual(done["final_result"]["status"],"sent")
        finally:
            conn.close()

    def test_customer_p1_history_keeps_closed_chain_queryable(self):
        import router_views as RV
        import p1_verification_service as P1
        import p1_retry_lifecycle as PRL
        import services as SV

        self._customer("CUS-P1H1", "P1 History", status="跟进中", tz="Asia/Shanghai")
        conn = db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1H1","CUS-P1H1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：email:EML-P1H1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,approved_content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P1H1","CUS-P1H1","x@example.com","x","x","scheduled","approved","h","h",now,now))
            vr=P1.record(conn,"TSK-P1H1",conclusion="confirmed_not_sent",email_mcp_state="not_found",note="not found",checked_by="test")
            SV.log_change(conn,"email_outbox","EML-P1H1","p1_retry_provenance",None,f"TSK-P1H1|{vr['id']}",reason="test",actor="test")
            PRL.apply_final_result(conn,source_kind="email",source_ref_id="EML-P1H1",status="sent",evidence="smtp sent")
            conn.commit()
        finally:
            conn.close()
        hist=RV.get_customer_p1_history("CUS-P1H1")
        self.assertEqual(hist["total"],1)
        self.assertEqual(hist["items"][0]["status"],"done")
        self.assertEqual(hist["items"][0]["chain"]["phase"],"completed_sent")
        self.assertEqual(hist["items"][0]["chain"]["provenance"]["verification_id"],vr["id"])

    def test_global_p1_history_filters_phase_channel_and_query(self):
        import router_views as RV
        import p1_verification_service as P1
        import p1_retry_lifecycle as PRL
        import services as SV

        self._customer("CUS-P1G1", "Global P1 Email", status="跟进中", tz="Asia/Shanghai")
        self._customer("CUS-P1G2", "Global P1 WhatsApp", status="跟进中", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            for tid,cid,key in (("TSK-P1G1","CUS-P1G1","email:EML-P1G1"),("TSK-P1G2","CUS-P1G2","whatsapp:WAO-P1G2")):
                conn.execute("""INSERT INTO tasks
                    (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                    VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                    (tid,cid,"核验","2026-09-25 10:00",f"【系统高风险异常待处理】\n异常键：{key}\n原因：未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,approved_content_hash,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P1G1","CUS-P1G1","x@example.com","x","x","scheduled","approved","h","h",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,extension_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1G2","CUS-P1G2","Buyer","8613000000999","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","h","BR-P1G2","failed",now,now))
            vr=P1.record(conn,"TSK-P1G1",conclusion="confirmed_not_sent",email_mcp_state="not_found",note="not found",checked_by="test")
            SV.log_change(conn,"email_outbox","EML-P1G1","p1_retry_provenance",None,f"TSK-P1G1|{vr['id']}",reason="test",actor="test")
            PRL.apply_final_result(conn,source_kind="email",source_ref_id="EML-P1G1",status="sent",evidence="smtp sent")
            conn.commit()
        finally: conn.close()
        all_rows=RV.get_p1_history(limit=50)
        ids={x["id"] for x in all_rows["items"]}
        self.assertIn("TSK-P1G1",ids); self.assertIn("TSK-P1G2",ids)
        sent=RV.get_p1_history(phase="completed_sent",source_kind="email",limit=50)
        self.assertEqual([x["id"] for x in sent["items"]],["TSK-P1G1"])
        wa=RV.get_p1_history(q="Global P1 WhatsApp",source_kind="whatsapp",status="open",limit=50)
        self.assertEqual([x["id"] for x in wa["items"]],["TSK-P1G2"])

    def test_p1_summary_counts_open_waiting_failed_and_closed(self):
        import p1_retry_lifecycle as PRL
        import p1_verification_service as P1
        import services as SV

        self._customer("CUS-P1S1", "P1 Summary", status="跟进中", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            for tid,key,status in (("TSK-P1S1","email:EML-P1S1","open"),("TSK-P1S2","email:EML-P1S2","open"),("TSK-P1S3","email:EML-P1S3","open")):
                conn.execute("""INSERT INTO tasks
                    (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                    VALUES(?,?,?,?, 'action','A',?,?,?, ?,0)""",
                    (tid,"CUS-P1S1","核验","2026-09-25 10:00",f"【系统高风险异常待处理】\n异常键：{key}\n风险类型：{ {'TSK-P1S1':'send_result_unconfirmed','TSK-P1S2':'cancel_unconfirmed','TSK-P1S3':'send_result_unconfirmed'}[tid] }\n原因：未确认",status,now,now))
            for eid,st in (("EML-P1S1","scheduled"),("EML-P1S2","failed"),("EML-P1S3","scheduled")):
                conn.execute("""INSERT INTO email_outbox
                    (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,approved_content_hash,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (eid,"CUS-P1S1","x@example.com","x","x",st,"approved","h","h",now,now))
            for tid,eid,state in (("TSK-P1S1","EML-P1S1","not_found"),("TSK-P1S2","EML-P1S2","not_found"),("TSK-P1S3","EML-P1S3","not_found")):
                vr=P1.record(conn,tid,conclusion="confirmed_not_sent",email_mcp_state=state,note="not sent",checked_by="test")
                SV.log_change(conn,"email_outbox",eid,"p1_retry_provenance",None,f"{tid}|{vr['id']}",reason="test",actor="test")
            PRL.apply_final_result(conn,source_kind="email",source_ref_id="EML-P1S3",status="sent",evidence="smtp sent")
            conn.commit()
            s=PRL.summary(conn)
            self.assertEqual(s["total"],3)
            self.assertEqual(s["open"],2)
            self.assertEqual(s["closed"],1)
            self.assertEqual(s["waiting_result"],1)
            self.assertEqual(s["retry_failed"],1)
            self.assertEqual(s["completed_sent"],1)
            self.assertEqual(s["risk_counts"]["send_result_unconfirmed"],2)
            self.assertEqual(s["risk_counts"]["cancel_unconfirmed"],1)
            self.assertEqual(s["open_risk_counts"]["send_result_unconfirmed"],1)
            self.assertEqual(s["open_risk_counts"]["cancel_unconfirmed"],1)
        finally: conn.close()

    def test_attention_center_does_not_count_closed_p1_history(self):
        import router_email as RE
        import p1_verification_service as P1
        import p1_retry_lifecycle as PRL
        import services as SV

        self._customer("CUS-P1A1", "P1 Attention Closed", status="跟进中", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1A1","CUS-P1A1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：email:EML-P1A1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,approved_content_hash,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P1A1","CUS-P1A1","x@example.com","x","x","scheduled","approved","h","h",0,now,now))
            vr=P1.record(conn,"TSK-P1A1",conclusion="confirmed_not_sent",email_mcp_state="not_found",note="not sent",checked_by="test")
            SV.log_change(conn,"email_outbox","EML-P1A1","p1_retry_provenance",None,f"TSK-P1A1|{vr['id']}",reason="test",actor="test")
            PRL.apply_final_result(conn,source_kind="email",source_ref_id="EML-P1A1",status="sent",evidence="smtp sent")
            conn.execute("UPDATE email_outbox SET status='sent',needs_attention=0 WHERE id='EML-P1A1'")
            conn.commit()
        finally: conn.close()
        attn=RE.attention_center(limit=500)
        self.assertNotIn("EML-P1A1", {x["ref_id"] for x in attn["items"]})
        conn=db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT status FROM tasks WHERE id='TSK-P1A1'").fetchone()["status"],"done")
        finally: conn.close()

    def test_attention_center_explains_open_reason_next_step_and_resolution_condition(self):
        import router_email as RE

        self._customer("CUS-ATTN1", "Attention Explain", status="跟进中", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,needs_attention,delivery_status,last_bounce_reason,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ATTN1","CUS-ATTN1","bad@example.com","x","x","sent","approved","h",1,"bounced","5.1.1",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ATTN1","CUS-ATTN1","Buyer","8613000000101","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","failed",1,"目标聊天仍在加载",now,now))
            conn.execute("""INSERT INTO whatsapp_inbound
                (id,phone_e164,message_key,direction,timestamp_text,message_type,body,content_hash,match_status,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAI-ATTN1","923001234567","k-attn1","inbound","now","text","Please quote HALS-770 CIF Busan","h","unmatched",now,now))
            conn.commit()
        finally: conn.close()
        rows={x["ref_id"]:x for x in RE.attention_center(limit=500)["items"]}
        for rid in ("EML-ATTN1","WAO-ATTN1","WAI-ATTN1"):
            self.assertTrue(rows[rid]["why_open"])
            self.assertTrue(rows[rid]["next_step"])
            self.assertTrue(rows[rid]["resolves_when"])
            self.assertTrue(rows[rid]["handle_view"])
        self.assertIn("needs_attention", rows["EML-ATTN1"]["resolves_when"])
        self.assertIn("安全重排", rows["WAO-ATTN1"]["next_step"])
        self.assertIn("match_status", rows["WAI-ATTN1"]["resolves_when"])

    def test_attention_whatsapp_probe_is_read_only_and_surfaces_sent_evidence(self):
        import router_email as RE
        self._customer("CUS-ATP1","Attention Probe",status="跟进中",tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ATP1","CUS-ATP1","Buyer","8613000000111","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","BR-ATP1","failed",1,now,now))
            conn.commit()
        finally: conn.close()
        old=RE.WSC.task_by_external
        try:
            RE.WSC.task_by_external=lambda external_id:{"external_id":external_id,"state":"sent","extension_status":"sent"}
            p=RE.probe_attention_whatsapp("WAO-ATP1")["probe"]
            self.assertTrue(p["read_only"]); self.assertTrue(p["has_sent_evidence"])
            self.assertIn("bridge_state:sent",p["sent_evidence"])
        finally: RE.WSC.task_by_external=old
        conn=db.get_conn()
        try:
            row=conn.execute("SELECT status,needs_attention,sent_event_id FROM whatsapp_outbox WHERE id='WAO-ATP1'").fetchone()
            self.assertEqual(row["status"],"failed"); self.assertEqual(row["needs_attention"],1); self.assertIsNone(row["sent_event_id"])
        finally: conn.close()

    def test_whatsapp_full_probe_combines_transport_and_fresh_web_history_without_mutation(self):
        import router_email as RE
        self._customer("CUS-ATPF1","Attention Full Probe",status="跟进中",tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            msg="Unique outbound verification text 12345"
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,bridge_task_id,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-ATPF1","CUS-ATPF1","Buyer","8613000000222",msg,"2099-01-01 10:00","confirm_before_send","failed","approved","h","BR-ATPF1","failed",1,"目标聊天仍在加载",now,now))
            conn.commit()
        finally: conn.close()
        old_task=RE.WSC.task_by_external; old_job=RE.WSC.history_job; old_hist=RE.WSC.history_messages
        try:
            RE.WSC.task_by_external=lambda external_id:{"external_id":external_id,"state":"imported","extension_status":"failed"}
            RE.WSC.history_job=lambda job_id:{"id":job_id,"phone_e164":"8613000000222","state":"completed","created_at":1000,"parser_error":0,"partial":0}
            RE.WSC.history_messages=lambda phone_e164,limit=120:{"messages":[{"message_key":"m1","direction":"outbound","timestamp_text":"10:01","text":"Unique outbound verification text 12345","synced_at":1500}]}
            conn=db.get_conn()
            try:p=RE._wa_complete_probe(conn,"WAO-ATPF1","JOB-1")
            finally:conn.close()
            self.assertEqual(p["conclusion"],"confirmed_sent")
            self.assertEqual(len(p["web"]["exact_outbound_matches"]),1)
            self.assertTrue(p["web"]["clean_complete_read"])
        finally:
            RE.WSC.task_by_external=old_task; RE.WSC.history_job=old_job; RE.WSC.history_messages=old_hist
        conn=db.get_conn()
        try:
            row=conn.execute("SELECT status,needs_attention,sent_event_id FROM whatsapp_outbox WHERE id='WAO-ATPF1'").fetchone()
            self.assertEqual(row["status"],"failed"); self.assertEqual(row["needs_attention"],1); self.assertIsNone(row["sent_event_id"])
        finally:conn.close()

    def test_p1_verification_accepts_complete_probe_evidence_without_dispatch(self):
        import p1_verification_service as P1
        self._customer("CUS-P1PF1","P1 Prefill Evidence",status="跟进中",tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1PF1","CUS-P1PF1","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：whatsapp:WAO-P1PF1\n原因：未确认",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1PF1","CUS-P1PF1","Buyer","8613000000333","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","BR-P1PF1","failed",1,now,now))
            evidence={"source":"attention_complete_whatsapp_probe","history_job_id":"JOB-P1PF1","web":{"clean_complete_read":True,"exact_outbound_matches":[]}}
            vr=P1.record(conn,"TSK-P1PF1",conclusion="confirmed_not_sent",bridge_state="imported",extension_status="failed",evidence=evidence,note="人工确认完整只读核验结果",checked_by="web")
            conn.commit()
            self.assertEqual(vr["evidence"]["source"],"attention_complete_whatsapp_probe")
            self.assertEqual(vr["evidence"]["history_job_id"],"JOB-P1PF1")
            row=conn.execute("SELECT status,sent_event_id FROM whatsapp_outbox WHERE id='WAO-P1PF1'").fetchone()
            self.assertEqual(row["status"],"failed"); self.assertIsNone(row["sent_event_id"])
        finally:conn.close()

    def test_p1_auto_escalation_only_for_high_risk_not_ordinary_failures(self):
        import attention_task_sync as ATS
        self._customer("CUS-P1RULE", "P1 Rules", status="跟进中", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            # Ordinary WA failed: must stay ordinary attention only.
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1R-ORD","CUS-P1RULE","Buyer","8613000000401","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","failed",1,"目标聊天仍在加载",now,now))
            # Ordinary email bounce/sent: must not become P1.
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,needs_attention,delivery_status,last_bounce_reason,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-P1R-ORD","CUS-P1RULE","bad@example.com","x","x","sent","approved","h",1,"bounced","5.1.1",now,now))
            # True high-risk WA: cancel requested / result not confirmed.
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1R-HI","CUS-P1RULE","Buyer","8613000000402","x","2099-01-01 10:00","confirm_before_send","scheduled","approved","h","pending",1,"客户已回复；Bridge 已接受取消请求，等待扩展确认",now,now))
            # True state conflict: outbox failed but explicit sent evidence exists.
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1R-CONFLICT","CUS-P1RULE","Buyer","8613000000403","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","sent",1,"failure after send evidence",now,now))
            conn.commit()
            active=ATS._active_high_risk(conn)
            self.assertNotIn("whatsapp:WAO-P1R-ORD",active)
            self.assertNotIn("email:EML-P1R-ORD",active)
            self.assertEqual(active["whatsapp:WAO-P1R-HI"]["risk_code"],"cancel_unconfirmed")
            self.assertEqual(active["whatsapp:WAO-P1R-CONFLICT"]["risk_code"],"state_conflict_sent_vs_unsent")
            result=ATS.reconcile(conn); conn.commit()
            self.assertEqual(len(result["created"]),2)
            notes=[r["note"] for r in conn.execute("SELECT note FROM tasks WHERE customer_id='CUS-P1RULE' AND status='open' AND note LIKE '【系统高风险异常待处理】%'")]
            self.assertEqual(len(notes),2)
            self.assertTrue(any("风险类型：cancel_unconfirmed" in n for n in notes))
            self.assertTrue(any("风险类型：state_conflict_sent_vs_unsent" in n for n in notes))
        finally: conn.close()

    def test_email_p1_state_conflict_sent_vs_failed(self):
        import attention_task_sync as ATS
        d={"status":"failed","needs_attention":1,"smtp_status":"sent","crm_event_id":None,"sent_at":None,"error":"worker reported failure"}
        reason=ATS._email_p1_reason(d)
        self.assertIsNotNone(reason)
        self.assertEqual(reason[0],"state_conflict_sent_vs_failed")
        ordinary={"status":"failed","needs_attention":1,"smtp_status":"failed","crm_event_id":None,"sent_at":None,"error":"connection timeout"}
        self.assertIsNone(ATS._email_p1_reason(ordinary))

    def test_p1_risk_type_flows_into_chain_attention_and_history_filter(self):
        import attention_task_sync as ATS
        import p1_retry_lifecycle as PRL
        import router_email as RE
        import router_views as RV
        self._customer("CUS-P1RT1","P1 Risk Type",status="跟进中",tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1RT1","CUS-P1RT1","Buyer","8613000000555","x","2099-01-01 10:00","confirm_before_send","scheduled","approved","h","pending",1,"客户已回复；Bridge 已接受取消请求，等待扩展确认",now,now))
            result=ATS.reconcile(conn); conn.commit()
            self.assertEqual(len(result["created"]),1)
            tid=result["created"][0]
            chain=PRL.chain(conn,tid)
            self.assertEqual(chain["risk_code"],"cancel_unconfirmed")
            self.assertIn("等待扩展确认",chain["risk_reason"])
        finally: conn.close()
        attn=RE.attention_center(limit=500)
        item=next(x for x in attn["items"] if x["ref_id"]=="WAO-P1RT1")
        self.assertEqual(item["p1_risk_code"],"cancel_unconfirmed")
        hist=RV.get_p1_history(risk_code="cancel_unconfirmed",limit=500)
        self.assertIn(tid,{x["id"] for x in hist["items"]})
        other=RV.get_p1_history(risk_code="state_conflict_sent_vs_unsent",limit=500)
        self.assertNotIn(tid,{x["id"] for x in other["items"]})

    def test_p1_verification_cannot_be_reused_for_second_retry(self):
        import p1_verification_service as P1
        import services as SV
        self._customer("CUS-P1ONCE","P1 Once",status="跟进中",tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'action','A',?,'open',?,?,0)""",
                ("TSK-P1ONCE","CUS-P1ONCE","核验","2026-09-25 10:00","【系统高风险异常待处理】\n异常键：whatsapp:WAO-P1ONCE\n风险类型：send_result_unconfirmed\n原因：未确认",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,content_hash,approved_content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-P1ONCE","CUS-P1ONCE","Buyer","8613000000666","x","2099-01-01 10:00","confirm_before_send","failed","approved","h","h","BR-P1ONCE","failed",1,now,now))
            vr=P1.record(conn,"TSK-P1ONCE",conclusion="confirmed_not_sent",bridge_state="failed",extension_status="failed",note="checked",checked_by="test")
            first=P1.validate_retry_provenance(conn,task_id="TSK-P1ONCE",verification_id=vr["id"],source_kind="whatsapp",source_ref_id="WAO-P1ONCE")
            self.assertEqual(first["verification_id"],vr["id"])
            SV.log_change(conn,"whatsapp_outbox","WAO-P1ONCE","p1_retry_provenance",None,f"TSK-P1ONCE|{vr['id']}",reason="used once",actor="test")
            with self.assertRaises(P1.VerificationError) as ctx:
                P1.validate_retry_provenance(conn,task_id="TSK-P1ONCE",verification_id=vr["id"],source_kind="whatsapp",source_ref_id="WAO-P1ONCE")
            self.assertIn("已经用于一次安全重排",str(ctx.exception))
        finally:conn.close()

    def test_bulk_manual_import_does_not_manufacture_reply_lifecycle(self):
        import router_write as RW

        self._customer("CUS-BULK1", "Bulk Reply", status="已发邮件", tz="Asia/Shanghai")
        with db.get_conn() as owner_conn:
            owner_conn.execute("""UPDATE customers SET owner_user_id='usr_alex'
                WHERE id='CUS-BULK1'""")
        payload = RW.BulkEventsIn(events=[
            RW.EventIn(channel="email", direction="in", event_type="客户回复",
                       occurred_at_bj="2026-09-24 16:00:00", subject="Re: quote", body="Please quote AO-1010"),
            RW.EventIn(channel="whatsapp", direction="in", event_type="客户回复",
                       occurred_at_bj="2026-09-24 15:00:00", body="Earlier message"),
        ])
        result = RW.bulk_events("CUS-BULK1", payload)
        self.assertEqual(result["written"], 2)
        conn = db.get_conn()
        try:
            customer = conn.execute("SELECT status,last_touch_at FROM customers WHERE id='CUS-BULK1'").fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE customer_id='CUS-BULK1' AND status='open' AND note LIKE '【客户新回复待处理】%'").fetchone()
            self.assertEqual(customer["status"], "已发邮件")
            self.assertIsNone(customer["last_touch_at"])
            self.assertIsNone(task)
            records=conn.execute("""SELECT channel,event_type,source
                FROM events WHERE customer_id='CUS-BULK1'
                ORDER BY occurred_at_bj DESC""").fetchall()
            self.assertEqual(len(records),2)
            self.assertEqual(tuple(records[0]),(
                "other","其他","signed_manual_private:usr_alex:email"))
            self.assertEqual(tuple(records[1]),(
                "other","其他","signed_manual_private:usr_alex:whatsapp"))
            self.assertFalse(result["verified_reply"])
        finally:
            conn.close()

    def test_patch_unproven_old_event_cannot_manufacture_verified_reply(self):
        import router_write as RW
        from fastapi import HTTPException

        self._customer("CUS-PATCH1", "Patch Reply", status="已发WhatsApp", tz="Asia/Shanghai")
        with db.get_conn() as owner_conn:
            owner_conn.execute("""UPDATE customers SET owner_user_id='usr_alex'
                WHERE id='CUS-PATCH1'""")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-PATCH1","CUS-PATCH1","whatsapp","in","其他","2026-09-24 16:10:00","Need MSDS","manual","src-patch1",now))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(HTTPException) as error:
            RW.patch_event("EVT-PATCH1", RW.EventPatch(
                data={"event_type":"客户回复", "body":"Need MSDS and TDS"},
                reason="Unverified manual data"))
        self.assertEqual(error.exception.status_code,409)
        conn = db.get_conn()
        try:
            customer = conn.execute("SELECT status FROM customers WHERE id='CUS-PATCH1'").fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE customer_id='CUS-PATCH1' AND status='open' AND note LIKE '【客户新回复待处理】%'").fetchone()
            self.assertEqual(customer["status"], "已发WhatsApp")
            self.assertIsNone(task)
            self.assertEqual(conn.execute(
                "SELECT event_type FROM events WHERE id='EVT-PATCH1'"
                ).fetchone()["event_type"],"其他")
        finally:
            conn.close()

    def test_startup_reconcile_repairs_missed_stale_reply_context(self):
        import reply_draft_context_guard as RDG

        self._customer("CUS-REC1", "Reconcile Stale", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RECOLD","CUS-REC1","email","in","客户回复","2026-09-24 08:00:00","old","test","src-recold",now))
            conn.execute("""INSERT INTO events
                (id,customer_id,channel,direction,event_type,occurred_at_bj,body,source,source_hash,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("EVT-RECNEW","CUS-REC1","whatsapp","in","客户回复","2026-09-24 09:00:00","new","test","src-recnew",now))
            conn.execute("""INSERT INTO email_inbound
                (id,imap_folder,imap_uidvalidity,imap_uid,message_id_norm,references_json,to_json,cc_json,attachments_json,
                 received_at_bj,kind,match_status,customer_id,event_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("INB-REC1","INBOX","1","801","<rec1>","[]","[]","[]","[]","2026-09-24 08:00:00",
                 "reply","applied","CUS-REC1","EVT-RECOLD",now,now))
            conn.execute("""INSERT INTO email_reply_analysis
                (id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,status,risk_flags_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("AIR-REC1","INB-REC1","CUS-REC1","EVT-RECOLD","test","v","ih","analyzed","[]",now,now))
            result=RDG.reconcile_all_stale_reply_contexts(conn)
            conn.commit()
            self.assertEqual(result["customersChecked"],1)
            self.assertEqual(result["staleEmailAssists"],1)
            self.assertEqual(conn.execute("SELECT status FROM email_reply_analysis WHERE id='AIR-REC1'").fetchone()["status"],"stale")
        finally:
            conn.close()

    def test_manual_whatsapp_cancel_waits_for_confirmation_then_resolves_warnings(self):
        import notification_service as NS
        import router_whatsapp as RW

        self._customer("CUS-CAN1", "WA Cancel", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-CAN1", "CUS-CAN1", "Buyer", whatsapp="+8613000000301")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,
                 content_hash,approved_content_hash,bridge_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-CAN1","CUS-CAN1","CON-CAN1","Buyer","8613000000301","old reply","2099-01-01 10:00",
                 "confirm_before_send","scheduled","approved","hash-can1","hash-can1","BR-CAN1","pending",0,now,now))
            NS.upsert_notification(conn,dedupe_key="stale-reply-draft:WhatsApp:WAO-CAN1:EVT-OLD",
                kind="stale_reply_draft",severity="warning",title="stale",customer_id="CUS-CAN1")
            NS.upsert_notification(conn,dedupe_key="wa-manual-cancel-failed:WAO-CAN1",
                kind="whatsapp_cancel_failed",severity="warning",title="failed",customer_id="CUS-CAN1")
            conn.commit()
        finally:
            conn.close()
        original=RW.WSC.cancel_task
        try:
            RW.WSC.cancel_task=lambda **kw:{"ok":True,"state":"cancel_requested","id":"BR-CAN1"}
            first=RW.cancel_whatsapp_schedule("WAO-CAN1",RW.WhatsAppCancelIn(reason="new reply"))
            self.assertEqual(first["scheduler"]["state"],"cancel_requested")
            self.assertEqual(first["item"]["status"],"scheduled")
            self.assertEqual(first["item"]["needs_attention"],1)
            RW.WSC.cancel_task=lambda **kw:{"ok":True,"state":"cancelled","id":"BR-CAN1"}
            second=RW.cancel_whatsapp_schedule("WAO-CAN1",RW.WhatsAppCancelIn(reason="retry cancel"))
            self.assertEqual(second["item"]["status"],"cancelled")
            self.assertEqual(second["item"]["approval_status"],"revoked")
        finally:
            RW.WSC.cancel_task=original
        conn=db.get_conn()
        try:
            rows=conn.execute("SELECT dedupe_key,is_resolved FROM crm_notifications WHERE customer_id='CUS-CAN1'").fetchall()
            state={r["dedupe_key"]:r["is_resolved"] for r in rows}
            self.assertEqual(state["stale-reply-draft:WhatsApp:WAO-CAN1:EVT-OLD"],1)
            self.assertEqual(state["wa-manual-cancel-failed:WAO-CAN1"],1)
        finally:
            conn.close()

    def test_whatsapp_result_sync_cancel_failed_keeps_scheduled_and_warns(self):
        import notification_service as NS
        import whatsapp_result_sync as WRS

        self._customer("CUS-RSYNC1", "Cancel Failed Sync", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-RSYNC1", "CUS-RSYNC1", "Buyer", whatsapp="+8613000000401")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,
                 content_hash,approved_content_hash,bridge_task_id,extension_task_id,extension_status,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-RSYNC1","CUS-RSYNC1","CON-RSYNC1","Buyer","8613000000401","old reply","2099-01-01 10:00",
                 "confirm_before_send","scheduled","approved","hash-rs1","hash-rs1","BR-RSYNC1","EXT-RSYNC1","pending",0,now,now))
            conn.commit()
        finally:
            conn.close()
        original=WRS.WSC.task_by_external
        try:
            WRS.WSC.task_by_external=lambda external_id:{
                "id":"BR-RSYNC1","external_id":external_id,"state":"cancel_failed",
                "extension_task_id":"EXT-RSYNC1","extension_status":"pending",
                "error":"extension task is running; cannot safely auto-cancel",
            }
            result=WRS.sync_one("WAO-RSYNC1")
            self.assertEqual(result["status"],"scheduled")
        finally:
            WRS.WSC.task_by_external=original
        conn=db.get_conn()
        try:
            row=conn.execute("SELECT status,needs_attention,error FROM whatsapp_outbox WHERE id='WAO-RSYNC1'").fetchone()
            notice=conn.execute("SELECT kind,severity,is_resolved FROM crm_notifications WHERE dedupe_key='wa-stale-cancel-failed:WAO-RSYNC1'").fetchone()
            self.assertEqual(row["status"],"scheduled")
            self.assertEqual(row["needs_attention"],1)
            self.assertIn("cannot safely auto-cancel",row["error"])
            self.assertEqual(notice["kind"],"stale_reply_draft")
            self.assertEqual(notice["severity"],"warning")
            self.assertEqual(notice["is_resolved"],0)
        finally:
            conn.close()

    def test_whatsapp_result_sync_confirmed_cancel_clears_attention_and_resolves_stale_warnings(self):
        import notification_service as NS
        import whatsapp_result_sync as WRS

        self._customer("CUS-RSYNC2", "Cancel Confirmed Sync", status="已回复", tz="Asia/Shanghai")
        self._contact("CON-RSYNC2", "CUS-RSYNC2", "Buyer", whatsapp="+8613000000402")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,approval_status,
                 content_hash,approved_content_hash,bridge_task_id,extension_task_id,extension_status,needs_attention,error,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-RSYNC2","CUS-RSYNC2","CON-RSYNC2","Buyer","8613000000402","old reply","2099-01-01 10:00",
                 "confirm_before_send","scheduled","approved","hash-rs2","hash-rs2","BR-RSYNC2","EXT-RSYNC2","pending",1,
                 "waiting cancel",now,now))
            NS.upsert_notification(conn,dedupe_key="wa-stale-cancel-failed:WAO-RSYNC2",
                kind="stale_reply_draft",severity="warning",title="cancel failed",customer_id="CUS-RSYNC2")
            NS.upsert_notification(conn,dedupe_key="stale-reply-draft:WhatsApp:WAO-RSYNC2:EVT-OLD",
                kind="stale_reply_draft",severity="warning",title="stale",customer_id="CUS-RSYNC2")
            conn.commit()
        finally:
            conn.close()
        original=WRS.WSC.task_by_external
        try:
            WRS.WSC.task_by_external=lambda external_id:{
                "id":"BR-RSYNC2","external_id":external_id,"state":"cancelled",
                "extension_task_id":"EXT-RSYNC2","extension_status":"cancelled","error":None,
            }
            result=WRS.sync_one("WAO-RSYNC2")
            self.assertEqual(result["status"],"cancelled")
        finally:
            WRS.WSC.task_by_external=original
        conn=db.get_conn()
        try:
            row=conn.execute("SELECT status,approval_status,approved_content_hash,needs_attention,error FROM whatsapp_outbox WHERE id='WAO-RSYNC2'").fetchone()
            notices={r["dedupe_key"]:r["is_resolved"] for r in conn.execute("SELECT dedupe_key,is_resolved FROM crm_notifications WHERE customer_id='CUS-RSYNC2'")}
            self.assertEqual(row["status"],"cancelled")
            self.assertEqual(row["approval_status"],"revoked")
            self.assertIsNone(row["approved_content_hash"])
            self.assertEqual(row["needs_attention"],0)
            self.assertIsNone(row["error"])
            self.assertEqual(notices["wa-stale-cancel-failed:WAO-RSYNC2"],1)
            self.assertEqual(notices["stale-reply-draft:WhatsApp:WAO-RSYNC2:EVT-OLD"],1)
        finally:
            conn.close()

    def test_whatsapp_awaiting_confirmation_auto_closes_from_exact_history_evidence(self):
        import whatsapp_result_sync as WRS

        self._customer("CUS-AUTO-WA1", "Auto WA History", status="已发邮件", tz="Asia/Shanghai")
        self._contact("CON-AUTO-WA1", "CUS-AUTO-WA1", "Buyer", whatsapp="+8613000000901")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO tasks
                (id,customer_id,action,due_date,kind,priority,note,status,created_at,updated_at,is_send)
                VALUES(?,?,?,?, 'follow_up','A',?,'open',?,?,1)""",
                ("TSK-AUTO-WA1","CUS-AUTO-WA1","发送 WhatsApp","2026-09-28 13:00","test",now,now))
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,
                 approval_status,content_hash,approved_content_hash,bridge_task_id,extension_task_id,extension_status,
                 needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-AUTO-WA1","CUS-AUTO-WA1","CON-AUTO-WA1","TSK-AUTO-WA1","Buyer","8613000000901",
                 "Exact outbound text","2026-09-28 13:00","confirm_before_send","awaiting_confirmation",
                 "approved","h-auto","h-auto","BR-AUTO-WA1","EXT-AUTO-WA1","awaiting_confirmation",1,now,now))
            conn.commit()
        finally:
            conn.close()

        old_task=WRS.WSC.task_by_external
        old_hist=WRS.WSC.history_messages
        old_create=WRS.WSC.create_history_job
        try:
            WRS.WSC.task_by_external=lambda external_id:{
                "id":"BR-AUTO-WA1","external_id":external_id,"state":"imported",
                "extension_task_id":"EXT-AUTO-WA1","extension_status":"awaiting_confirmation","error":None,
            }
            WRS.WSC.history_messages=lambda phone_e164,limit=120:{
                "messages":[{
                    "message_key":"m-auto-wa1","direction":"outbound",
                    "timestamp_text":"下午1:00, 2026年9月28日","text":"Exact outbound text",
                    "content_hash":"same-hash","synced_at":1790571700000,
                }],
                "sync":{"last_sync_at":1790571700000,"last_job_id":"JOB-AUTO-WA1","partial":0,"parser_error":0},
            }
            WRS.WSC.create_history_job=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not start another history job"))
            result=WRS.sync_one("WAO-AUTO-WA1")
            self.assertEqual(result["status"],"sent")
            self.assertTrue(result["history_evidence"])
        finally:
            WRS.WSC.task_by_external=old_task
            WRS.WSC.history_messages=old_hist
            WRS.WSC.create_history_job=old_create

        conn=db.get_conn()
        try:
            outbox=conn.execute("SELECT * FROM whatsapp_outbox WHERE id='WAO-AUTO-WA1'").fetchone()
            task=conn.execute("SELECT * FROM tasks WHERE id='TSK-AUTO-WA1'").fetchone()
            event=conn.execute("SELECT * FROM events WHERE id=?",(outbox["sent_event_id"],)).fetchone()
            self.assertEqual(outbox["status"],"sent")
            self.assertEqual(outbox["needs_attention"],0)
            self.assertEqual(outbox["extension_status"],"awaiting_confirmation")
            self.assertEqual(task["status"],"done")
            self.assertIsNotNone(event)
            self.assertEqual(event["occurred_at_bj"],"2026-09-28 13:00:00")
            self.assertEqual(event["body"],"Exact outbound text")
        finally:
            conn.close()

    def test_whatsapp_manual_not_sent_closes_outbox_without_sent_event(self):
        import whatsapp_result_sync as WRS

        self._customer("CUS-MAN-WA1", "Manual WA Resolution", status="已发邮件", tz="Asia/Shanghai")
        self._contact("CON-MAN-WA1", "CUS-MAN-WA1", "Buyer", whatsapp="+8613000000902")
        conn=db.get_conn()
        try:
            now=db.now_str()
            conn.execute("""INSERT INTO whatsapp_outbox
                (id,customer_id,contact_id,recipient_name,phone_e164,message,send_at_beijing,mode,status,
                 approval_status,content_hash,approved_content_hash,bridge_task_id,extension_task_id,extension_status,
                 needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("WAO-MAN-WA1","CUS-MAN-WA1","CON-MAN-WA1","Buyer","8613000000902","Not sent text",
                 "2026-09-28 13:00","confirm_before_send","awaiting_confirmation","approved","h-man","h-man",
                 "BR-MAN-WA1","EXT-MAN-WA1","awaiting_confirmation",1,now,now))
            conn.commit()
        finally:
            conn.close()

        result=WRS.manual_resolve("WAO-MAN-WA1",outcome="not_sent",note="人工核对未发送",actor="web")
        self.assertEqual(result["status"],"cancelled")

        conn=db.get_conn()
        try:
            outbox=conn.execute("SELECT * FROM whatsapp_outbox WHERE id='WAO-MAN-WA1'").fetchone()
            self.assertEqual(outbox["status"],"cancelled")
            self.assertEqual(outbox["approval_status"],"revoked")
            self.assertIsNone(outbox["approved_content_hash"])
            self.assertEqual(outbox["needs_attention"],0)
            self.assertIsNone(outbox["sent_event_id"])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM events WHERE customer_id='CUS-MAN-WA1' AND channel='whatsapp' AND direction='out'"
            ).fetchone()[0],0)
        finally:
            conn.close()

    def test_email_manual_cancel_requires_explicit_transport_confirmation(self):
        import notification_service as NS
        import router_email as RE
        import email_outbox_service as EOS
        from fastapi import HTTPException

        self._customer("CUS-ECAN1", "Email Cancel", status="已回复", tz="Asia/Shanghai")
        conn=db.get_conn()
        try:
            now=db.now_str()
            approved_hash=EOS.compute_content_hash({
                "to_addr":"buyer@example.com","cc":"","subject":"Re: quote","body_text":"old reply",
                "body_html":"","attachments_json":"[]","send_at_beijing":"2099-01-01 10:00",
                "reply_to_inbound_id":"","in_reply_to":"","references_json":"[]",
            })
            conn.execute("""INSERT INTO email_outbox
                (id,customer_id,to_addr,subject,body_text,send_at_beijing,status,approval_status,
                 content_hash,approved_content_hash,email_mcp_msgid,needs_attention,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("EML-ECAN1","CUS-ECAN1","buyer@example.com","Re: quote","old reply","2099-01-01 10:00",
                 "scheduled","approved",approved_hash,approved_hash,"MCP-ECAN1",1,now,now))
            NS.upsert_notification(conn,dedupe_key="stale-reply-draft:Email:EML-ECAN1:EVT-OLD",
                kind="stale_reply_draft",severity="warning",title="stale",customer_id="CUS-ECAN1",outbox_id="EML-ECAN1")
            conn.commit()
        finally:
            conn.close()
        old_health,old_cancel=RE.EMC.health,RE.EMC.cancel
        try:
            RE.EMC.health=lambda:{"ok":True}
            RE.EMC.cancel=lambda msgid:{"ok":False,"status":"not_cancelled","msgid":msgid}
            with self.assertRaises(HTTPException) as ctx:
                RE.cancel_scheduled_email("EML-ECAN1",RE.EmailCancelScheduleIn(reason="new reply"))
            self.assertEqual(ctx.exception.status_code,502)
            conn=db.get_conn()
            try:
                self.assertEqual(conn.execute("SELECT status FROM email_outbox WHERE id='EML-ECAN1'").fetchone()["status"],"scheduled")
            finally:
                conn.close()
            RE.EMC.cancel=lambda msgid:{"ok":True,"status":"cancelled","msgid":msgid}
            result=RE.cancel_scheduled_email("EML-ECAN1",RE.EmailCancelScheduleIn(reason="confirmed cancel"))
            self.assertEqual(result["item"]["status"],"cancelled")
            self.assertEqual(result["item"]["approval_status"],"revoked")
            self.assertEqual(result["item"]["send_at_beijing"],"2099-01-01 10:00")
            self.assertFalse(result["item"]["approval_valid"])
        finally:
            RE.EMC.health,RE.EMC.cancel=old_health,old_cancel
        conn=db.get_conn()
        try:
            row=conn.execute("""SELECT status,approval_status,approved_content_hash,
                                      email_mcp_msgid,scheduled_at,send_at_beijing,needs_attention
                               FROM email_outbox WHERE id='EML-ECAN1'""").fetchone()
            notice=conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key='stale-reply-draft:Email:EML-ECAN1:EVT-OLD'").fetchone()
            self.assertEqual(row["status"],"cancelled")
            self.assertEqual(row["approval_status"],"revoked")
            self.assertIsNone(row["approved_content_hash"])
            self.assertEqual(row["email_mcp_msgid"],"MCP-ECAN1")
            self.assertIsNone(row["scheduled_at"])
            self.assertEqual(row["send_at_beijing"],"2099-01-01 10:00")
            self.assertEqual(row["needs_attention"],0)
            self.assertEqual(notice["is_resolved"],1)
        finally:
            conn.close()

    def test_unmatched_and_ambiguous_never_create_events(self):
        self.histories["15550001111"] = {"messages": [
            {"direction": "inbound", "messageKey": "u1", "timestamp": "2026-09-20 10:30:00",
             "type": "text", "text": "Hello"},
        ]}
        unmatched = W.import_inbound("15550001111")
        self.assertEqual(unmatched["unmatched"], 1)
        self.assertEqual(unmatched["imported"], 0)

        self._customer("CUS-A1", "Amb A")
        self._customer("CUS-A2", "Amb B")
        self._contact("CON-A1", "CUS-A1", "A1", whatsapp="+66811112222")
        self._contact("CON-A2", "CUS-A2", "A2", whatsapp="+66811112222")
        self.histories["66811112222"] = {"messages": [
            {"direction": "inbound", "messageKey": "a1", "timestamp": "2026-09-20 11:00:00",
             "type": "text", "text": "Price?"},
        ]}
        ambiguous = W.import_inbound("66811112222")
        self.assertEqual(ambiguous["candidateCount"], 2)
        self.assertEqual(ambiguous["ambiguous"], 1)
        self.assertEqual(ambiguous["imported"], 0)

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
            statuses = {r["message_key"]: r["match_status"] for r in conn.execute("SELECT message_key,match_status FROM whatsapp_inbound")}
            self.assertEqual(statuses, {"u1": "unmatched", "a1": "ambiguous"})
        finally:
            conn.close()


    def test_unmatched_identity_groups_collapse_same_phone_and_preserve_raw_messages(self):
        self.histories["15550002222"] = {"messages": [
            {"direction": "inbound", "messageKey": "u1", "timestamp": "2026-09-20 10:30:00",
             "type": "text", "text": "Hello"},
            {"direction": "inbound", "messageKey": "u2", "timestamp": "2026-09-20 10:31:00",
             "type": "text", "text": "Are you there?"},
            {"direction": "inbound", "messageKey": "u3", "timestamp": "2026-09-20 10:32:00",
             "type": "text", "text": "Please reply"},
        ]}
        first = W.import_inbound("15550002222")
        self.assertEqual(first["unmatched"], 3)

        conn = db.get_conn()
        try:
            groups = W.unmatched_identity_groups(conn, limit=100, recent_per_group=5)
            self.assertEqual(len(groups), 1)
            group = groups[0]
            self.assertEqual(group["group_key"], "wa-inbound-phone:15550002222")
            self.assertEqual(group["phone_e164"], "15550002222")
            self.assertEqual(group["status"], "unmatched")
            self.assertEqual(group["message_count"], 3)
            self.assertEqual(group["unmatched_count"], 3)
            self.assertEqual(group["ambiguous_count"], 0)
            self.assertEqual(group["first_timestamp"], "2026-09-20 10:30:00")
            self.assertEqual(group["latest_timestamp"], "2026-09-20 10:32:00")
            self.assertEqual(group["latest_message"], "Please reply")
            self.assertEqual(
                [x["message_key"] for x in group["recent_messages"]],
                ["u3", "u2", "u1"],
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM whatsapp_inbound WHERE phone_e164='15550002222'"
                ).fetchone()[0],
                3,
            )
        finally:
            conn.close()

        self.histories["15550002222"]["messages"].append(
            {"direction": "inbound", "messageKey": "u4", "timestamp": "2026-09-20 10:40:00",
             "type": "text", "text": "Fourth message"}
        )
        W.import_inbound("15550002222")
        conn = db.get_conn()
        try:
            groups = W.unmatched_identity_groups(conn, limit=100)
            self.assertEqual(len(groups), 1)
            group = groups[0]
            self.assertEqual(group["group_key"], "wa-inbound-phone:15550002222")
            self.assertEqual(group["message_count"], 4)
            self.assertEqual(group["latest_message_id"], "u4")
            self.assertEqual(group["latest_message"], "Fourth message")
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM whatsapp_inbound WHERE phone_e164='15550002222'"
                ).fetchone()[0],
                4,
            )
        finally:
            conn.close()

    def test_attention_center_shows_one_identity_card_per_phone_group(self):
        import router_email as RE
        import router_whatsapp as RW

        self.histories["15550003333"] = {"messages": [
            {"direction": "inbound", "messageKey": "g1", "timestamp": "2026-09-20 09:00:00",
             "type": "text", "text": "We need AO-1010 for our polymer additives purchase."},
            {"direction": "inbound", "messageKey": "g2", "timestamp": "2026-09-20 09:10:00",
             "type": "text", "text": "Please quote CIF Busan."},
            {"direction": "inbound", "messageKey": "g3", "timestamp": "2026-09-20 09:20:00",
             "type": "text", "text": "Can you also share COA?"},
        ]}
        self.histories["15550004444"] = {"messages": [
            {"direction": "inbound", "messageKey": "h1", "timestamp": "2026-09-20 11:00:00",
             "type": "text", "text": "Please quote HALS-770, 500 kg."},
        ]}
        W.import_inbound("15550003333")
        W.import_inbound("15550004444")

        attention = RE.attention_center(limit=100)
        identity = [x for x in attention["items"] if x["kind"] == "identity"]
        by_phone = {x["phone_e164"]: x for x in identity}
        self.assertEqual(set(by_phone), {"15550003333", "15550004444"})
        grouped = by_phone["15550003333"]
        self.assertEqual(grouped["message_count"], 3)
        self.assertEqual(grouped["latest_message"], "Can you also share COA?")
        self.assertEqual(grouped["classification"], "suspected_customer_reply")
        self.assertEqual(grouped["time_range"], "2026-09-20 09:00:00 → 2026-09-20 09:20:00")
        self.assertEqual(grouped["group_key"], "wa-inbound-phone:15550003333")
        self.assertEqual(grouped["ref_id"], grouped["recent_messages"][0]["id"])
        self.assertIn("3 条消息", grouped["detail"])
        self.assertIn("所有 staged 消息", grouped["resolves_when"])

        endpoint = RW.list_whatsapp_inbound_groups(limit=100, recent_per_group=2)
        self.assertTrue(endpoint["read_only"])
        self.assertEqual(
            endpoint["counts"],
            {
                "groups": 2,
                "messages": 4,
                "irrelevant_external": 0,
                "suspected_customer_reply": 2,
                "identity_conflict": 0,
                "low_signal": 0,
                "attention_visible": 2,
            },
        )
        group = next(x for x in endpoint["items"] if x["phone_e164"] == "15550003333")
        self.assertEqual(len(group["recent_messages"]), 2)
        self.assertEqual(group["message_count"], 3)

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM whatsapp_inbound").fetchone()[0], 4)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], 0)
        finally:
            conn.close()


    def test_irrelevant_external_classifier_hides_only_clear_unmatched_solicitation(self):
        import router_email as RE
        import router_whatsapp as RW

        # Strong Tradewheel evidence is deliberately placed outside the API
        # recent-message display window; classification must still inspect the
        # full staged history for this phone.
        self.histories["15550005555"] = {"messages": [
            {"direction": "inbound", "messageKey": "tw1", "timestamp": "2026-09-20 08:00:00",
             "type": "text", "text": "Hello, I am from Tradewheel."},
            {"direction": "inbound", "messageKey": "tw2", "timestamp": "2026-09-20 08:01:00",
             "type": "text", "text": "We offer premium membership and buyer leads for exporters."},
            {"direction": "inbound", "messageKey": "tw3", "timestamp": "2026-09-20 08:02:00",
             "type": "text", "text": "Please let me know."},
            {"direction": "inbound", "messageKey": "tw4", "timestamp": "2026-09-20 08:03:00",
             "type": "text", "text": "Are you available?"},
            {"direction": "inbound", "messageKey": "tw5", "timestamp": "2026-09-20 08:04:00",
             "type": "text", "text": "Following up."},
            {"direction": "inbound", "messageKey": "tw6", "timestamp": "2026-09-20 08:05:00",
             "type": "text", "text": "Thanks."},
            {"direction": "inbound", "messageKey": "tw7", "timestamp": "2026-09-20 08:06:00",
             "type": "text", "text": "No worries sir"},
        ]}
        self.histories["15550006666"] = {"messages": [
            {"direction": "inbound", "messageKey": "crm1", "timestamp": "2026-09-20 09:00:00",
             "type": "text", "text": "We offer CRM software for exporters."},
            {"direction": "inbound", "messageKey": "crm2", "timestamp": "2026-09-20 09:01:00",
             "type": "text", "text": "Book a free demo this week."},
        ]}
        self.histories["15550007777"] = {"messages": [
            {"direction": "inbound", "messageKey": "safe1", "timestamp": "2026-09-20 10:00:00",
             "type": "text", "text": "Hello, I work in sales. Can you share your price?"},
            {"direction": "inbound", "messageKey": "safe2", "timestamp": "2026-09-20 10:01:00",
             "type": "text", "text": "We also use software internally."},
        ]}
        for phone in ("15550005555", "15550006666", "15550007777"):
            W.import_inbound(phone)

        endpoint = RW.list_whatsapp_inbound_groups(
            limit=100, recent_per_group=2
        )
        by_phone = {x["phone_e164"]: x for x in endpoint["items"]}
        tradewheel = by_phone["15550005555"]
        self.assertEqual(
            tradewheel["classification"], "irrelevant_external"
        )
        self.assertTrue(tradewheel["hide_from_attention"])
        self.assertEqual(
            tradewheel["rule_version"], "wa-unmatched-classifier-v1"
        )
        self.assertIn(
            "tradewheel_platform_sales",
            tradewheel["evidence"]["categories"],
        )
        self.assertEqual(len(tradewheel["recent_messages"]), 2)

        crm = by_phone["15550006666"]
        self.assertEqual(crm["classification"], "irrelevant_external")
        self.assertTrue(crm["hide_from_attention"])
        self.assertIn(
            "saas_software_sales", crm["evidence"]["categories"]
        )

        safe = by_phone["15550007777"]
        self.assertEqual(safe["classification"], "low_signal")
        self.assertTrue(safe["hide_from_attention"])

        self.assertEqual(
            endpoint["counts"],
            {
                "groups": 3,
                "messages": 11,
                "irrelevant_external": 2,
                "suspected_customer_reply": 0,
                "identity_conflict": 0,
                "low_signal": 1,
                "attention_visible": 0,
            },
        )

        attention = RE.attention_center(limit=100)
        visible = {
            x.get("phone_e164")
            for x in attention["items"]
            if x.get("kind") == "identity"
        }
        self.assertNotIn("15550005555", visible)
        self.assertNotIn("15550006666", visible)
        self.assertNotIn("15550007777", visible)

        conn = db.get_conn()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM whatsapp_inbound").fetchone()[0],
                11,
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], 0)
        finally:
            conn.close()

    def test_tradewheel_registration_pitch_is_irrelevant_external(self):
        self.histories["15550009999"] = {"messages": [
            {"direction": "inbound", "messageKey": "twr1", "timestamp": "2026-09-23 18:15:00",
             "type": "text", "text": "Alex, myself Huzaifa, international sales manager at Tradewheel.com"},
            {"direction": "inbound", "messageKey": "twr2", "timestamp": "2026-09-23 18:20:00",
             "type": "text", "text": "Well if you want to register yourself on tradewheel and wanna get 5-6 monthly legit buyer, let me know, I'll tell you the procedure"},
        ]}
        W.import_inbound("15550009999")
        conn = db.get_conn()
        try:
            group = W.unmatched_identity_groups(conn, limit=20)[0]
            self.assertEqual(group["classification"], "irrelevant_external")
            self.assertTrue(group["hide_from_attention"])
            self.assertIn(
                "tradewheel_platform_sales",
                group["evidence"]["categories"],
            )
            self.assertTrue(any(
                "register yourself on tradewheel" in x.lower()
                or "international sales manager at tradewheel" in x.lower()
                for x in group["evidence"]["solicitation_matches"]
            ))
        finally:
            conn.close()

    def test_ambiguous_phone_is_never_auto_hidden_as_irrelevant_external(self):
        self._customer("CUS-AMBX1", "Ambiguous X1")
        self._customer("CUS-AMBX2", "Ambiguous X2")
        self._contact("CON-AMBX1", "CUS-AMBX1", "Buyer A", whatsapp="+15550008888")
        self._contact("CON-AMBX2", "CUS-AMBX2", "Buyer B", whatsapp="+15550008888")
        self.histories["15550008888"] = {"messages": [
            {"direction": "inbound", "messageKey": "ambx1", "timestamp": "2026-09-20 11:00:00",
             "type": "text", "text": "We offer CRM software for exporters. Book a free demo."},
        ]}
        result = W.import_inbound("15550008888")
        self.assertEqual(result["ambiguous"], 1)

        conn = db.get_conn()
        try:
            group = W.unmatched_identity_groups(conn, limit=20)[0]
            self.assertEqual(group["status"], "ambiguous")
            self.assertEqual(group["classification"], "identity_conflict")
            self.assertFalse(group["hide_from_attention"])
            self.assertEqual(group["attention_reason"], "identity_conflict")
            self.assertEqual(
                group["reason"],
                "号码同时命中多个 CRM 联系人；身份冲突必须人工确认",
            )
        finally:
            conn.close()


    def test_suspected_customer_reply_requires_business_context_and_intent(self):
        import router_email as RE
        import router_whatsapp as RW

        self.histories["15550110001"] = {"messages": [
            {"direction": "inbound", "messageKey": "sr1", "timestamp": "2026-09-21 09:00:00",
             "type": "text", "text": "We need AO-1010 and HALS-770 for a polymer additive project."},
            {"direction": "inbound", "messageKey": "sr2", "timestamp": "2026-09-21 09:05:00",
             "type": "text", "text": "Please quote CIF Busan and send COA."},
        ]}
        self.histories["15550110002"] = {"messages": [
            {"direction": "inbound", "messageKey": "ls1", "timestamp": "2026-09-21 10:00:00",
             "type": "text", "text": "Price?"},
            {"direction": "inbound", "messageKey": "ls2", "timestamp": "2026-09-21 10:01:00",
             "type": "text", "text": "Hello, are you there?"},
        ]}
        self.histories["15550110003"] = {"messages": [
            {"direction": "inbound", "messageKey": "ls3", "timestamp": "2026-09-21 11:00:00",
             "type": "text", "text": "AO-1010"},
        ]}
        for phone in ("15550110001", "15550110002", "15550110003"):
            W.import_inbound(phone)

        endpoint = RW.list_whatsapp_inbound_groups(limit=100, recent_per_group=5)
        by_phone = {x["phone_e164"]: x for x in endpoint["items"]}

        suspected = by_phone["15550110001"]
        self.assertEqual(suspected["classification"], "suspected_customer_reply")
        self.assertFalse(suspected["hide_from_attention"])
        self.assertEqual(suspected["attention_reason"], "suspected_customer_reply")
        self.assertIn("AO-1010", suspected["evidence"]["product_mentions"])
        self.assertIn("HALS-770", suspected["evidence"]["product_mentions"])
        self.assertTrue(suspected["evidence"]["intent_matches"])

        price_only = by_phone["15550110002"]
        self.assertEqual(price_only["classification"], "low_signal")
        self.assertTrue(price_only["hide_from_attention"])
        self.assertTrue(price_only["evidence"]["intent_matches"])
        self.assertFalse(price_only["evidence"]["product_mentions"])
        self.assertFalse(price_only["evidence"]["domain_matches"])

        product_only = by_phone["15550110003"]
        self.assertEqual(product_only["classification"], "low_signal")
        self.assertTrue(product_only["hide_from_attention"])
        self.assertIn("AO-1010", product_only["evidence"]["product_mentions"])
        self.assertFalse(product_only["evidence"]["intent_matches"])

        self.assertEqual(
            endpoint["counts"],
            {
                "groups": 3,
                "messages": 5,
                "irrelevant_external": 0,
                "suspected_customer_reply": 1,
                "identity_conflict": 0,
                "low_signal": 2,
                "attention_visible": 1,
            },
        )

        attention = RE.attention_center(limit=100)
        identity = [x for x in attention["items"] if x["kind"] == "identity"]
        self.assertEqual(len(identity), 1)
        card = identity[0]
        self.assertEqual(card["phone_e164"], "15550110001")
        self.assertEqual(card["classification"], "suspected_customer_reply")
        self.assertEqual(card["priority"], 3)
        self.assertEqual(card["priority_group"], "疑似客户回复：身份待确认")
        self.assertEqual(card["title"], "疑似客户 WhatsApp 回复待确认身份")
        self.assertIn("产品/业务上下文", card["why_open"])

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM whatsapp_inbound").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0], 0)
        finally:
            conn.close()

    def test_known_crm_customer_name_plus_business_intent_is_suspected_reply(self):
        self._customer("CUS-KNOWN-WA", "Kanpur Plastipack Ltd")
        self.histories["15550110004"] = {"messages": [
            {"direction": "inbound", "messageKey": "kc1", "timestamp": "2026-09-21 12:00:00",
             "type": "text", "text": "Regarding Kanpur Plastipack Ltd, please send your quotation and lead time."},
        ]}
        W.import_inbound("15550110004")
        conn = db.get_conn()
        try:
            group = next(
                x for x in W.unmatched_identity_groups(conn, limit=100)
                if x["phone_e164"] == "15550110004"
            )
            self.assertEqual(group["classification"], "suspected_customer_reply")
            self.assertFalse(group["hide_from_attention"])
            self.assertIn(
                "CUS-KNOWN-WA:Kanpur Plastipack Ltd",
                group["evidence"]["crm_customer_mentions"],
            )
            self.assertTrue(group["evidence"]["intent_matches"])
        finally:
            conn.close()

    def test_human_confirmation_binds_phone_audits_and_imports(self):
        self._customer("CUS-U1", "Manual Target")
        self._contact("CON-U1", "CUS-U1", "Manual Bind")
        self.histories["15550001111"] = {"messages": [
            {"direction": "inbound", "messageKey": "u1", "timestamp": "2026-09-20 10:30:00",
             "type": "text", "text": "Hello"},
        ]}
        W.import_inbound("15550001111")
        conn = db.get_conn()
        try:
            staged_id = conn.execute("SELECT id FROM whatsapp_inbound WHERE message_key='u1'").fetchone()["id"]
        finally:
            conn.close()

        result = W.confirm_identity(staged_id, "CON-U1")
        self.assertEqual(result["imported"], 1)
        self.assertEqual(result["candidateCount"], 1)

        conn = db.get_conn()
        try:
            contact = conn.execute("SELECT whatsapp FROM contacts WHERE id='CON-U1'").fetchone()
            staged = conn.execute("SELECT match_status,event_id FROM whatsapp_inbound WHERE message_key='u1'").fetchone()
            changes = conn.execute("SELECT entity,field FROM change_log WHERE entity_id IN ('CON-U1',?)", (staged_id,)).fetchall()
            self.assertEqual(contact["whatsapp"], "+15550001111")
            self.assertEqual(staged["match_status"], "imported")
            self.assertTrue(staged["event_id"])
            self.assertGreaterEqual(len(changes), 2)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
