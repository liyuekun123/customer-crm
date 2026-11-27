import os
import json
import tempfile
import unittest
from unittest.mock import patch

import db
import email_ai_sync as SYNC
import services as SV


class EmailAISyncQueueTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp()
        os.close(fd)
        os.unlink(self.path)
        conn = db.get_conn(self.path)
        db.init_db(conn)
        now = "2026-09-29 10:00:00"
        conn.execute(
            "INSERT INTO customers(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("CUS-Q1", "Queue Customer", "已回复", now, now),
        )
        conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email,role) VALUES(?,?,?,?,?)",
            ("CON-Q1", "CUS-Q1", "Buyer", "buyer@example.com", "Purchase"),
        )
        for suffix, received, body in (
            ("1", "2026-09-29 10:00:00", "Please send samples."),
            ("2", "2026-09-29 11:00:00", "Please add two more grades."),
        ):
            event_id = f"EVT-Q{suffix}"
            inbound_id = f"INB-Q{suffix}"
            conn.execute(
                """INSERT INTO events
                   (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,
                    subject,body,source,source_hash,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (event_id, "CUS-Q1", "CON-Q1", "email", "in", "客户回复",
                 received, "Re: samples", body, "test", f"src-{suffix}", received),
            )
            conn.execute(
                """INSERT INTO email_inbound
                   (id,imap_folder,imap_uidvalidity,imap_uid,message_id,message_id_norm,references_json,
                    from_name,from_addr,to_json,cc_json,subject,body_text,attachments_json,received_at_bj,
                    kind,match_status,customer_id,contact_id,event_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (inbound_id, "INBOX", "1", suffix, f"<q{suffix}@example.com>",
                 f"<q{suffix}@example.com>", "[]", "Buyer", "buyer@example.com", "[]", "[]",
                 "Re: samples", body, "[]", received, "reply", "applied", "CUS-Q1",
                 "CON-Q1", event_id, received, received),
            )
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.path)

    def _conn(self):
        return db.get_conn(self.path)

    def test_status_only_lists_latest_customer_reply(self):
        with patch.object(SYNC, "get_conn", side_effect=self._conn):
            result = SYNC.status()
        self.assertEqual([row["inbound_id"] for row in result["pending"]], ["INB-Q2"])

    def test_sync_only_analyzes_latest_customer_reply(self):
        analyzed = []

        def analyze(conn, inbound_id, create_draft=True):
            analyzed.append(inbound_id)
            return {"status": "analyzed", "created_draft": False}

        with (
            patch.object(SYNC, "get_conn", side_effect=self._conn),
            patch.object(SYNC.AIP, "provider_status", return_value={"configured": True}),
            patch.object(SYNC.AIS, "analyze_inbound", side_effect=analyze),
        ):
            result = SYNC.sync_once(limit=20)
        self.assertEqual(analyzed, ["INB-Q2"])
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["analyzed"], 1)

    def test_failed_analysis_obeys_retry_backoff_and_attempt_cap(self):
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO email_reply_analysis(
                     id,inbound_id,customer_id,event_id,provider,prompt_version,input_hash,
                     status,error,failure_count,next_retry_at,created_at,updated_at,analyzed_at
                   ) VALUES(
                     'AIR-Q2','INB-Q2','CUS-Q1','EVT-Q2','codex','v1','hash-q2',
                     'failed','timeout',1,'2099-01-01 00:00:00',
                     '2026-09-29 11:00:00','2026-09-29 11:00:00','2026-09-29 11:00:00'
                   )"""
            )
            conn.commit()
        finally:
            conn.close()

        with patch.object(SYNC, "get_conn", side_effect=self._conn):
            deferred = SYNC.status()
        self.assertEqual(deferred["pending"], [])
        self.assertEqual(deferred["retry_deferred"], 1)
        self.assertEqual(deferred["retry_exhausted"], 0)

        conn = self._conn()
        try:
            conn.execute(
                """UPDATE email_reply_analysis
                   SET next_retry_at='2000-01-01 00:00:00'
                   WHERE id='AIR-Q2'"""
            )
            conn.commit()
        finally:
            conn.close()
        with patch.object(SYNC, "get_conn", side_effect=self._conn):
            due = SYNC.status()
        self.assertEqual([x["inbound_id"] for x in due["pending"]], ["INB-Q2"])

        conn = self._conn()
        try:
            conn.execute(
                """UPDATE email_reply_analysis
                   SET failure_count=?,next_retry_at=NULL
                   WHERE id='AIR-Q2'""",
                (SYNC._MAX_FAILED_ATTEMPTS,),
            )
            conn.commit()
        finally:
            conn.close()
        with patch.object(SYNC, "get_conn", side_effect=self._conn):
            exhausted = SYNC.status()
        self.assertEqual(exhausted["pending"], [])
        self.assertEqual(exhausted["retry_deferred"], 0)
        self.assertEqual(exhausted["retry_exhausted"], 1)

    def test_sync_stamps_inbound_source_evidence(self):
        def analyze(conn, inbound_id, create_draft=True):
            SV.log_change(
                conn,
                "email_inbound",
                inbound_id,
                "audit_probe",
                None,
                "analyzed",
                reason="audit wrapper probe",
                actor="system",
            )
            return {"status": "analyzed", "created_draft": False}

        with (
            patch.object(SYNC, "get_conn", side_effect=self._conn),
            patch.object(SYNC.AIP, "provider_status", return_value={"configured": True}),
            patch.object(SYNC.AIS, "analyze_inbound", side_effect=analyze),
        ):
            SYNC.sync_once(limit=20)

        conn = self._conn()
        try:
            row = conn.execute(
                """SELECT * FROM change_log
                   WHERE entity='email_inbound' AND entity_id='INB-Q2'
                   ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertTrue(row["worker_run_id"].startswith("email-ai-sync:INB-Q2:"))
            evidence = json.loads(row["evidence_json"])
            self.assertEqual(evidence["worker"], "email_ai_sync")
            self.assertEqual(evidence["inbound_id"], "INB-Q2")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
