"""Isolated durable audit recovery with a real temporary SQLite writer lock."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import antigravity_audit_outbox as O
import email_ai_provider as A


class NativeAuditOutboxTests(unittest.TestCase):
    def test_locked_sqlite_preserves_exact_terminal_metadata_and_replays_once(self):
        with tempfile.TemporaryDirectory() as td:
            settings=Path(td)/"settings.json"
            dbpath=Path(td)/"audit.db"
            lock=sqlite3.connect(dbpath)
            lock.execute("CREATE TABLE audits(id TEXT PRIMARY KEY,status TEXT,error TEXT,receipt TEXT)")
            lock.commit()
            meta={"audit_id":"PCA-0123456789ABCDEF","provider_mode":"antigravity",
                  "task_name":"generate_initial_outreach_v1","receipt_id":"a"*20,
                  "started_at":"2026-12-02 10:00:00","finished_at":"2026-12-02 10:05:01",
                  "raw_prompt":"must not persist","result":"must not persist"}
            def writer(data,*,status,error):
                try:
                    with sqlite3.connect(dbpath,timeout=.05) as conn:
                        conn.execute("INSERT OR REPLACE INTO audits VALUES(?,?,?,?)",
                            (data["audit_id"],status,error,data["receipt_id"]))
                    return True
                except sqlite3.OperationalError:return False
            try:
                lock.execute("BEGIN IMMEDIATE")
                with patch.object(A,"RUNTIME_SETTINGS_PATH",settings),patch.object(A,"_persist_provider_call_audit",side_effect=writer):
                    self.assertFalse(O.submit(settings,meta,status="result_uncertain",error="research_process_timeout",writer=writer))
                    target=O.root(settings)/(meta["audit_id"]+".json")
                    self.assertTrue(target.is_file())
                    self.assertEqual(target.stat().st_mode&0o777,0o600)
                    self.assertNotIn("must not persist",target.read_text())
                    self.assertEqual(A.flush_native_provider_audits()["pending"],1)
                    lock.rollback()
                    self.assertEqual(A.flush_native_provider_audits(),{"replayed":1,"pending":0,"invalid":0})
                    self.assertEqual(A.flush_native_provider_audits()["replayed"],0)
                    self.assertEqual(lock.execute("SELECT * FROM audits").fetchall(),
                        [(meta["audit_id"],"result_uncertain","research_process_timeout","a"*20)])
            finally:lock.close()
