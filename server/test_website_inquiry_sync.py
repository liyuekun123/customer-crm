import os
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

os.environ["CRM_TEST_MODE"] = "1"
os.environ["WEBSITE_INQUIRY_SYNC_ENABLED"] = "0"

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import db
from importers import common as C
import task_work_service as TWS
import email_ai_service as EAIS
import email_ai_sync as EAISYNC
import website_inquiry_sync as WIS
import inbound_reply_task_service as IRT
import services as SV


class WebsiteInquirySyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = db.DB_PATH
        db.DB_PATH = str(Path(self.tmp.name) / "crm.db")
        conn = db.get_conn()
        db.init_db(conn)
        conn.commit()
        conn.close()

    def tearDown(self):
        db.DB_PATH = self.old_db
        self.tmp.cleanup()

    def _state(self, cursor=0, boot=1):
        conn = db.get_conn()
        try:
            WIS._ensure_state(conn)
            WIS._set_state(
                conn,
                last_remote_id=cursor,
                bootstrap_completed=bool(boot),
                last_error=None,
                synced=True,
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _record(rid, **overrides):
        row = {
            "id": rid,
            "acode": "en",
            "company": "Acme Polymers Ltd.",
            "contacts": "Alice Buyer",
            "email": "alice@acme-polymers.example",
            "mobile": "+1 555 010 9988",
            "content": "Please quote AO-1010, 1 MT, CIF Los Angeles.",
            "create_time": "2026-10-04 09:15:00",
        }
        row.update(overrides)
        return row

    def test_first_run_bootstraps_without_importing_history(self):
        calls = []

        def fetch(after, *, limit):
            calls.append((after, limit))
            return {"ok": True, "schema_ready": True, "max_id": 18, "records": []}

        out = WIS.sync_once(fetcher=fetch)
        self.assertTrue(out["ok"])
        self.assertTrue(out["bootstrapped"])
        self.assertEqual(out["last_remote_id"], 18)
        self.assertEqual(calls, [(None, 20)])

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM website_inbound").fetchone()[0], 0)
            state = dict(conn.execute(
                "SELECT * FROM website_inquiry_sync_state WHERE scope=?", (WIS._SCOPE,)
            ).fetchone())
            self.assertEqual(state["last_remote_id"], 18)
            self.assertEqual(state["bootstrap_completed"], 1)
        finally:
            conn.close()

    def test_valid_inquiry_creates_customer_contact_event_reply_review_and_ai_inbound(self):
        self._state(cursor=10)

        def fetch(after, *, limit):
            self.assertEqual(after, 10)
            return {
                "ok": True, "schema_ready": True, "max_id": 11,
                "records": [self._record(11)],
            }

        out = WIS.sync_once(fetcher=fetch)
        self.assertTrue(out["ok"])
        self.assertEqual(out["applied"], 1)
        self.assertEqual(out["last_remote_id"], 11)

        conn = db.get_conn()
        try:
            customer = dict(conn.execute("SELECT * FROM customers").fetchone())
            self.assertEqual(customer["name"], "Acme Polymers Ltd.")
            self.assertEqual(customer["priority"], "A")
            self.assertEqual(customer["source_primary"], "Website Inquiry")
            self.assertEqual(customer["first_touch_at"], "2026-10-04 09:15:00")

            contact = dict(conn.execute("SELECT * FROM contacts").fetchone())
            self.assertEqual(contact["name"], "Alice Buyer")
            self.assertEqual(contact["email"], "alice@acme-polymers.example")
            self.assertEqual(contact["is_primary"], 1)

            event = dict(conn.execute("SELECT * FROM events").fetchone())
            self.assertEqual(event["channel"], "web_form")
            self.assertEqual(event["direction"], "in")
            self.assertEqual(event["event_type"], "询价")
            self.assertEqual(event["intent"], "询价")
            self.assertEqual(event["message_id"], "website:11")

            task = dict(conn.execute("SELECT * FROM tasks").fetchone())
            self.assertEqual(task["task_type"], "reply_review")
            self.assertEqual(task["priority"], "A")
            self.assertEqual(task["requires_approval"], 1)
            self.assertEqual(task["auto_policy"], "analyze_reply")
            self.assertIn("官网表单", task["action"])
            classification = TWS.classify_task(task)
            self.assertEqual(classification["inferred_task_type"], "reply_review")

            inbound = dict(conn.execute("SELECT * FROM email_inbound").fetchone())
            self.assertEqual(inbound["id"], "INB-WEB-0000000011")
            self.assertEqual(inbound["imap_folder"], "website-form")
            self.assertEqual(inbound["imap_uidvalidity"], "luokechem-v1")
            self.assertEqual(inbound["imap_uid"], "11")
            self.assertEqual(inbound["kind"], "reply")
            self.assertEqual(inbound["match_status"], "applied")
            self.assertEqual(inbound["match_method"], "website_form")
            self.assertEqual(inbound["from_addr"], "alice@acme-polymers.example")
            self.assertEqual(inbound["event_id"], event["id"])
            self.assertEqual(inbound["task_id"], task["id"])
            self.assertIsNone(inbound["ai_ignored_at"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 0)

            audit = dict(conn.execute("SELECT * FROM website_inbound").fetchone())
            self.assertEqual(audit["remote_message_id"], 11)
            self.assertEqual(audit["status"], "applied")
            self.assertEqual(audit["customer_id"], customer["id"])
            self.assertEqual(audit["event_id"], event["id"])
            self.assertEqual(audit["task_id"], task["id"])

            note = dict(conn.execute(
                "SELECT * FROM crm_notifications WHERE dedupe_key='website-inquiry-received:11'"
            ).fetchone())
            self.assertEqual(note["customer_id"], customer["id"])
        finally:
            conn.close()

    def test_repeat_sync_is_idempotent(self):
        self._state(cursor=20)
        record = self._record(21)

        def first_fetch(after, *, limit):
            return {"ok": True, "schema_ready": True, "max_id": 21, "records": [record]}

        first = WIS.sync_once(fetcher=first_fetch)
        self.assertEqual(first["applied"], 1)

        def second_fetch(after, *, limit):
            self.assertEqual(after, 21)
            return {"ok": True, "schema_ready": True, "max_id": 21, "records": []}

        second = WIS.sync_once(fetcher=second_fetch)
        self.assertTrue(second["ok"])
        conn = db.get_conn()
        try:
            for table in ("customers", "contacts", "events", "tasks", "website_inbound", "email_inbound"):
                self.assertEqual(
                    conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1, table
                )
        finally:
            conn.close()

    def test_manual_no_reply_is_terminal_for_same_event_but_not_new_inquiry(self):
        self._state(cursor=90)
        first=WIS.sync_once(fetcher=lambda after,limit: {
            "ok":True,"schema_ready":True,"max_id":91,
            "records":[self._record(91)]})
        self.assertEqual(first["applied"],1)
        conn=db.get_conn()
        try:
            original=dict(conn.execute("SELECT * FROM tasks").fetchone())
            event_id=original["event_id"]
            conn.execute(
                "UPDATE tasks SET status='done',done_at='2026-10-04 10:00:00' WHERE id=?",
                (original["id"],))
            SV.log_change(conn,"tasks",original["id"],"status","open","done",
                reason="本人判断已核验客户回复无需继续回复",actor="usr_synthetic")
            # Model an old worker which already recreated the same event.
            conn.execute(
                """INSERT INTO tasks(id,customer_id,event_id,source_event_id,
                   status,kind,task_type,action,note,created_at)
                   VALUES('TSK-SYN-REOPEN',?,?,?,?,?,?,?,?,?)""",
                (original["customer_id"],event_id,event_id,"open","action",
                 "reply_review",original["action"],original["note"],
                 "2026-10-04 10:01:00"))
            result=IRT.reconcile_all_reply_review_tasks(conn)
            self.assertIn("TSK-SYN-REOPEN",result["closed"])
            self.assertEqual(conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-SYN-REOPEN'").fetchone()[0],"done")
            again=IRT.reconcile_all_reply_review_tasks(conn)
            self.assertFalse(again["created"])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE customer_id=?",
                (original["customer_id"],)).fetchone()[0],2)
            conn.commit()
        finally:
            conn.close()
        second=WIS.sync_once(fetcher=lambda after,limit: {
            "ok":True,"schema_ready":True,"max_id":92,
            "records":[self._record(92,create_time="2030-10-04 11:00:00",
                                     content="A new question: can you quote AO-168?")]})
        self.assertEqual(second["applied"],1)
        conn=db.get_conn()
        try:
            new_event=conn.execute(
                "SELECT event_id FROM website_inbound WHERE remote_message_id=92"
            ).fetchone()[0]
            self.assertNotEqual(new_event,event_id)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE event_id=? AND status='open'",
                (new_event,)).fetchone()[0],1)
        finally:
            conn.close()

    def test_existing_customer_is_merged_instead_of_duplicated(self):
        self._state(cursor=30)
        conn = db.get_conn()
        try:
            cid, action = C.upsert_customer(
                conn,
                db.IdGen(conn, "customers", "CUS"),
                name="Acme Polymers Ltd.",
                domain="acme-polymers.example",
                source_file="manual",
                source_ref="existing",
                source_primary="Trade Fair",
            )
            self.assertEqual(action, "created")
            old_primary = C.add_contact(
                conn,
                db.IdGen(conn, "contacts", "CON"),
                cid,
                name="Existing Buyer",
                email="existing@acme-polymers.example",
                is_primary=1,
                source="manual",
            )
            conn.commit()
        finally:
            conn.close()

        def fetch(after, *, limit):
            return {
                "ok": True, "schema_ready": True, "max_id": 31,
                "records": [self._record(31)],
            }

        out = WIS.sync_once(fetcher=fetch)
        self.assertTrue(out["ok"])
        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)
            audit = dict(conn.execute("SELECT * FROM website_inbound").fetchone())
            self.assertEqual(audit["customer_id"], cid)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
            primaries = [
                dict(r) for r in conn.execute(
                    "SELECT id,email,is_primary FROM contacts WHERE customer_id=? ORDER BY id", (cid,)
                )
            ]
            self.assertEqual(sum(int(r["is_primary"] or 0) for r in primaries), 1)
            self.assertEqual(
                next(r["id"] for r in primaries if int(r["is_primary"] or 0) == 1),
                old_primary,
            )
            new_contact = next(r for r in primaries if r["email"] == "alice@acme-polymers.example")
            self.assertEqual(new_contact["is_primary"], 0)
        finally:
            conn.close()

    def test_two_website_inquiries_only_latest_enters_ai_queue(self):
        self._state(cursor=70)

        def fetch(after, *, limit):
            return {
                "ok": True,
                "schema_ready": True,
                "max_id": 72,
                "records": [
                    self._record(
                        71,
                        content="Please quote AO-1010.",
                        create_time="2026-10-04 09:15:00",
                    ),
                    self._record(
                        72,
                        content="Please quote AO-1010 and include CIF Los Angeles.",
                        create_time="2026-10-04 09:20:00",
                    ),
                ],
            }

        out = WIS.sync_once(fetcher=fetch)
        self.assertTrue(out["ok"])
        self.assertEqual(out["applied"], 2)
        self.assertEqual(out["last_remote_id"], 72)

        with patch.object(EAISYNC, "get_conn", side_effect=lambda: db.get_conn()):
            pending = EAISYNC.status()["pending"]
        self.assertEqual([row["inbound_id"] for row in pending], ["INB-WEB-0000000072"])

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM website_inbound").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
            task = dict(conn.execute("SELECT * FROM tasks").fetchone())
            latest_event = conn.execute(
                "SELECT event_id FROM website_inbound WHERE remote_message_id=72"
            ).fetchone()["event_id"]
            self.assertEqual(task["event_id"], latest_event)
            self.assertIn("处理客户官网询盘（官网表单）", task["action"])
            self.assertIn(latest_event, task["note"])
        finally:
            conn.close()

    def test_website_inquiry_reuses_ai_quote_pipeline_and_stays_awaiting_approval(self):
        self._state(cursor=60)

        def fetch(after, *, limit):
            return {
                "ok": True, "schema_ready": True, "max_id": 61,
                "records": [self._record(61)],
            }

        out = WIS.sync_once(fetcher=fetch)
        self.assertTrue(out["ok"])
        self.assertEqual(out["applied"], 1)

        with patch.object(EAISYNC, "get_conn", side_effect=lambda: db.get_conn()):
            pending = EAISYNC.status()["pending"]
        self.assertEqual([row["inbound_id"] for row in pending], ["INB-WEB-0000000061"])

        catalog_conn = db.get_conn()
        try:
            catalog_conn.execute(
                """INSERT INTO products(code,name,cas,category,applications,aliases,source)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    "AO-1010", "Antioxidant 1010", "6683-19-8", "antioxidant",
                    "", "AO 1010,1010", "test catalog",
                ),
            )
            catalog_conn.commit()
        finally:
            catalog_conn.close()

        ai_result = {
            "summary": "Customer requests a quotation for AO-1010.",
            "intent": "询价",
            "requested_products": ["AO-1010"],
            "requested_actions": ["quote"],
            "questions": [],
            "suggested_next_step": "Prepare a quotation for approval.",
            "suggested_reply_subject": "Re: AO-1010 quotation",
            "suggested_reply_body": "Thank you. I will check the price and revert.",
            "confidence": 0.96,
            "risk_flags": [],
        }
        calculator = {
            "ok": True,
            "source_url": "https://quote.example/api/quote-history",
            "quotes": {
                "AO-1010": {
                    "product": "AO-1010",
                    "price": 2.80,
                    "currency": "USD",
                    "unit": "kg",
                    "quote_mode": "FOB",
                    "destination": None,
                    "history_id": 101,
                    "source": "quote_calculator",
                },
            },
            "missing_prices": [],
            "mode_hint": None,
            "error": None,
        }

        conn = db.get_conn()
        try:
            task = dict(conn.execute("SELECT * FROM tasks").fetchone())
        finally:
            conn.close()

        provider_status = {
            "configured": True,
            "mode": "fake",
            "effective_model": "test-model",
        }
        with patch.object(EAISYNC, "get_conn", side_effect=lambda: db.get_conn()), patch.object(
            EAISYNC.AIP, "provider_status", return_value=provider_status
        ), patch.object(
            EAIS.AIP, "analyze", return_value=ai_result
        ), patch.object(
            EAIS.QCS, "lookup_latest", return_value=calculator
        ):
            worker = EAISYNC.sync_once(limit=20)

        self.assertTrue(worker["ok"])
        self.assertEqual(worker["checked"], 1)
        self.assertEqual(worker["analyzed"], 1)
        self.assertEqual(worker["needs_review"], 0)
        self.assertEqual(worker["failed"], 0)
        self.assertEqual(worker["drafts_created"], 1)

        conn = db.get_conn()
        try:
            analyzed = EAIS.get_analysis(conn, "INB-WEB-0000000061")
            self.assertIsNotNone(analyzed)
            self.assertEqual(analyzed["status"], "analyzed")
            outbox = dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",
                (analyzed["reply_outbox_id"],),
            ).fetchone())
            self.assertEqual(outbox["status"], "awaiting_approval")
            self.assertEqual(outbox["approval_status"], "awaiting_approval")
            self.assertEqual(outbox["to_addr"], "alice@acme-polymers.example")
            self.assertEqual(outbox["task_id"], task["id"])
            self.assertEqual(outbox["reply_to_inbound_id"], "INB-WEB-0000000061")
            self.assertFalse(outbox["in_reply_to"])
            self.assertIn(outbox["references_json"], (None, "", "[]"))
            # A historical quote under a different Incoterm is not an
            # authorized CIF Los Angeles price. Keep the field blank for
            # human pricing review; never fabricate USD 2.80 FOB Qingdao.
            self.assertIn("AO-1010 unspecified | CIF Los: USD ____/kg",
                          outbox["body_text"])
            self.assertNotIn("AO-1010: USD 2.80/kg FOB Qingdao",
                             outbox["body_text"])
            self.assertNotIn("I will check the price and revert", outbox["body_text"])
            self.assertIsNone(outbox["approved_at"])
            self.assertIsNone(outbox["scheduled_at"])
            self.assertIsNone(outbox["sent_at"])

            status = WIS.status()
            self.assertEqual(status["pipeline"]["ai_pending"], 0)
            self.assertEqual(status["pipeline"]["ai_analyzed"], 1)
            self.assertEqual(status["pipeline"]["awaiting_approval"], 1)
            self.assertEqual(status["pipeline"]["requires_attention"], 0)
            self.assertEqual(status["recent"][0]["ai_status"], "analyzed")
            self.assertEqual(status["recent"][0]["draft_status"], "awaiting_approval")
        finally:
            conn.close()

        with patch.object(EAISYNC, "get_conn", side_effect=lambda: db.get_conn()), patch.object(
            EAISYNC.AIP, "provider_status", return_value=provider_status
        ):
            second_worker = EAISYNC.sync_once(limit=20)
        self.assertEqual(second_worker["checked"], 0)

        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_reply_analysis").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0], 1)
        finally:
            conn.close()

    def test_bad_row_is_audited_and_does_not_block_following_valid_row(self):
        self._state(cursor=40)

        def fetch(after, *, limit):
            return {
                "ok": True, "schema_ready": True, "max_id": 42,
                "records": [
                    self._record(41, email=""),
                    self._record(42, company="Beta Additives", contacts="Bob", email="bob@beta.example"),
                ],
            }

        out = WIS.sync_once(fetcher=fetch)
        self.assertTrue(out["ok"])
        self.assertEqual(out["needs_review"], 1)
        self.assertEqual(out["applied"], 1)
        self.assertEqual(out["last_remote_id"], 42)

        conn = db.get_conn()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT remote_message_id,status,error FROM website_inbound ORDER BY remote_message_id"
            )]
            self.assertEqual([r["status"] for r in rows], ["needs_review", "applied"])
            self.assertIn("email", rows[0]["error"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM crm_notifications WHERE dedupe_key='website-inquiry-needs-review:41'"
            ).fetchone())
        finally:
            conn.close()

    def test_high_confidence_spam_is_quarantined_without_crm_customer_or_ai_work(self):
        self._state(cursor=80)
        record = self._record(
            81, company="google", contacts="83881365525",
            email="ingeiiv7braun@mail.com",
            content="Jfeuwgduwefhw fuhefyugewfhqwyfuewu uwqduiqwhfqefhwdunwfe",
        )
        with patch.object(WIS, "_IS_LANJING", True):
            out = WIS.sync_once(fetcher=lambda after, *, limit: {
                "ok": True, "schema_ready": True, "max_id": 81, "records": [record]
            })
        self.assertTrue(out["ok"])
        self.assertEqual(out["spam_quarantined"], 1)
        self.assertEqual(out["last_remote_id"], 81)
        conn = db.get_conn()
        try:
            audit = dict(conn.execute("SELECT * FROM website_inbound WHERE remote_message_id=81").fetchone())
            self.assertEqual(audit["status"], "spam_quarantined")
            self.assertIn("random-looking", audit["error"])
            for table in ("customers", "contacts", "events", "tasks", "email_inbound"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        finally:
            conn.close()

    def test_spam_screen_does_not_block_real_buyer_with_free_mail_or_no_sku(self):
        with patch.object(WIS, "_IS_LANJING", True):
            self.assertIsNone(WIS._spam_reason(self._record(
                82, company="Independent Buyer", contacts="David", email="david@gmail.com",
                content="Could you provide details about your additives for our flexible packaging?"
            )))

    def test_admin_can_release_quarantined_inquiry_into_normal_review_pipeline(self):
        self._state(cursor=90)
        record = self._record(
            91, company="google", contacts="83881365525",
            content="Jfeuwgduwefhw fuhefyugewfhqwyfuewu uwqduiqwhfqefhwdunwfe",
        )
        with patch.object(WIS, "_IS_LANJING", True):
            WIS.sync_once(fetcher=lambda after, *, limit: {
                "ok": True, "schema_ready": True, "max_id": 91, "records": [record]
            })
            result = WIS.release_quarantined(91)
        self.assertEqual(result["status"], "applied")
        conn = db.get_conn()
        try:
            self.assertEqual(conn.execute(
                "SELECT status FROM website_inbound WHERE remote_message_id=91"
            ).fetchone()[0], "applied")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0], 1)
        finally:
            conn.close()

    def test_fetch_error_does_not_advance_cursor(self):
        self._state(cursor=50)

        def fetch(after, *, limit):
            raise WIS.WebsiteInquirySyncError("simulated ssh failure")

        out = WIS.sync_once(fetcher=fetch)
        self.assertFalse(out["ok"])
        self.assertEqual(out["last_remote_id"], 50)
        conn = db.get_conn()
        try:
            state = dict(conn.execute(
                "SELECT * FROM website_inquiry_sync_state WHERE scope=?", (WIS._SCOPE,)
            ).fetchone())
            self.assertEqual(state["last_remote_id"], 50)
            self.assertIn("simulated ssh failure", state["last_error"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
