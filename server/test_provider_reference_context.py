"""Lossless writing inputs using fictional data only, no provider/network calls."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import provider_reference_context as REF
import email_ai_service as AI
import email_followup_service as FOLLOW
import initial_outreach_ai as INITIAL


class ReferencePacketTests(unittest.TestCase):
    def test_first_touch_keeps_more_than_ten_evidence_records_and_long_text(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE prospect_product_matches(product_code,match_type,match_score,reason,evidence_count,candidate_id);
            CREATE TABLE discovery_products(product_code,category,is_active);
            CREATE TABLE products(code,name,category,applications,source);
            CREATE TABLE prospect_evidence(id,product_code,evidence_type,source_url,
                source_title,raw_text,confidence,provenance,candidate_id);
        """)
        for i in range(15):
            conn.execute("INSERT INTO prospect_evidence VALUES(?,?,?,?,?,?,?,?,?)",
                         (str(i), "", "website_page", "https://example.invalid",
                          "synthetic", "x" * 3000 + f"TAIL-{i}", 0.9, "fixture", "target"))
        conn.execute("INSERT INTO prospect_evidence VALUES(?,?,?,?,?,?,?,?,?)",
                     ("other", "", "website_page", "", "", "PRIVATE", 1, "", "other"))
        _, evidence, _ = INITIAL._match_context(conn, "target")
        self.assertEqual(len(evidence), 15)
        self.assertTrue(all(len(e["text"]) > 3000 for e in evidence))
        self.assertNotIn("PRIVATE", json.dumps(evidence))

    def test_full_sources_indexes_and_tail_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            context = {"customer": {"id": "synthetic"},
                       "recent_history": [{"id": str(i), "body": "x" * 9000 + str(i)}
                                          for i in range(45)],
                       "inbound": {"body": "current question"}}
            packed, audit = REF.prepare(context, Path(td))
            self.assertEqual(packed["inbound"], context["inbound"])
            sources = packed["crm_reference_sources"]
            self.assertEqual(json.loads(Path(sources["full_context_path"]).read_text()), context)
            ref = packed["recent_history"]["_full_reference"]
            self.assertEqual(json.loads(Path(ref["full_source_path"]).read_text()),
                             context["recent_history"])
            self.assertEqual(len(json.loads(Path(ref["record_index_path"]).read_text())), 45)
            self.assertLess(audit["inline_context_bytes"], audit["full_context_bytes"])
            self.assertEqual(Path(ref["full_source_path"]).stat().st_mode & 0o777, 0o600)
            self.assertEqual(REF.prepare(context, Path(td))[1]["source_hash"], audit["source_hash"])
            context["recent_history"][-1]["body"] += "changed tail"
            self.assertNotEqual(REF.prepare(context, Path(td))[1]["source_hash"], audit["source_hash"])

    def test_large_current_mail_requires_full_read(self):
        with tempfile.TemporaryDirectory() as td:
            body = "长正文" * 30000 + "FINAL QUESTION"
            packed, _ = REF.prepare({"inbound": {"body": body}}, Path(td))
            ref = packed["inbound"]["body"]["_full_reference"]
            self.assertTrue(ref["must_read_before_drafting"])
            self.assertIn(ref["full_source_path"],
                          packed["crm_reference_sources"]["required_source_paths"])
            self.assertEqual(json.loads(Path(ref["full_source_path"]).read_text()), body)

    def test_history_after_fortieth_event_and_full_tail_survive(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE events(id,customer_id,channel,direction,event_type,
                occurred_at_bj,subject,summary,body,related_products,outcome);
            CREATE TABLE quotes(customer_id,product_code,product_name,created_at,valid_until,id);
        """)
        for i in range(50):
            conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (str(i), "synthetic", "email", "in", "客户回复",
                          f"2026-01-{i:02}", "Subject", "summary" * 1000,
                          "body" * 2000 + f"TAIL-{i}", "[]", ""))
        conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     ("other", "different", "email", "in", "客户回复", "later",
                      "private", "", "OTHER CUSTOMER", "[]", ""))
        conn.execute("ALTER TABLE events ADD COLUMN message_id TEXT")
        # Mailbox isolation has its own integration suite; this fixture checks
        # customer filtering and the old chronological LIMIT 40 regression.
        with patch.object(AI.LBC, "PUBLIC_BRAND", "luoke"):
            history = AI._recent_history(conn, "synthetic", None)
            memory = FOLLOW._followup_memory(conn, {"id": "task", "customer_id": "synthetic"},
                                             history=history, focus_products=[])
        self.assertEqual(len(history), 50)
        self.assertEqual(len(memory["customer_replies"]), 50)
        self.assertTrue(memory["customer_replies"][-1]["body_excerpt"].endswith("TAIL-49"))
        self.assertEqual(len(history[0]["summary"]), 7000)
        self.assertNotIn("OTHER CUSTOMER", json.dumps(memory))


if __name__ == "__main__":
    unittest.main()
