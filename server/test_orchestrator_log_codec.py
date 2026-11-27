import json
import sqlite3
import unittest

import orchestrator_log_codec as codec


class CodecTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE worker_orchestrator_steps(run_id TEXT, step_index INTEGER, step_name TEXT, result_json TEXT)")
        self.result = {"ok": True, "data": "合成测试" * 10000}
        self.conn.execute("INSERT INTO worker_orchestrator_steps VALUES (?,?,?,?)",
                          ("ORC-SYN", 1, "synthetic", json.dumps(self.result)))
        self.payload = {"ok": True, "outcome": "completed", "steps": [
            {"index": 1, "name": "synthetic", "result": self.result, "duration_ms": 1}]}

    def tearDown(self):
        self.conn.close()

    def test_exact_roundtrip_and_size(self):
        raw = codec.encode(self.conn, "ORC-SYN", self.payload)
        self.assertEqual(codec.decode(self.conn, "ORC-SYN", raw), self.payload)
        self.assertLess(len(raw.encode()), len(json.dumps(self.payload, ensure_ascii=False).encode()) / 10)

    def test_legacy_and_mismatched_result_kept(self):
        self.assertEqual(codec.decode(self.conn, "ORC-SYN", json.dumps(self.payload)), self.payload)
        self.payload["steps"][0]["result"] = {"ok": False, "error": "synthetic"}
        raw = codec.encode(self.conn, "ORC-SYN", self.payload)
        self.assertNotIn("_step_refs", json.loads(raw))
        self.assertEqual(codec.decode(self.conn, "ORC-SYN", raw), self.payload)

    def test_missing_or_tampered_step_fails_closed(self):
        raw = codec.encode(self.conn, "ORC-SYN", self.payload)
        self.conn.execute("UPDATE worker_orchestrator_steps SET result_json='{}'")
        with self.assertRaises(ValueError):
            codec.decode(self.conn, "ORC-SYN", raw)
        self.conn.execute("DELETE FROM worker_orchestrator_steps")
        with self.assertRaises(ValueError):
            codec.decode(self.conn, "ORC-SYN", raw)

    def test_partial_failure_preserved(self):
        self.payload["outcome"] = "partial_failure"
        self.payload["steps"][0]["partial_failures"] = [{"path": "synthetic", "error": "mock"}]
        self.assertEqual(codec.decode(self.conn, "ORC-SYN", codec.encode(self.conn, "ORC-SYN", self.payload)), self.payload)
