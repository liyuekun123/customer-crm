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

    def test_snapshot_compression_is_lossless_and_preserves_sql_metadata(self):
        raw = json.dumps(
            {
                "discovery_run_id": "DRN-9999",
                "daily_run": {"id": "DAR-9999"},
                "result": {"run_id": "WRK-9999"},
                "today": {"rows": ["合成测试" * 100] * 100},
            },
            ensure_ascii=False,
        )
        for name in ("notification_cleanup", "recalculate_today", "daily_acquisition", "general_task_worker", "resolve_stale_drafts"):
            packed = codec.encode_step(name, raw)
            self.assertLess(len(packed.encode()), len(raw.encode()) / 5)
            self.assertEqual(codec.decode_step(name, packed), raw)
            self.assertEqual(codec.encode_step(name, packed), packed)
            envelope = json.loads(packed)
            if name == "daily_acquisition":
                self.assertEqual(envelope.get("discovery_run_id"), "DRN-9999")
                self.assertEqual(envelope.get("daily_run_id"), "DAR-9999")
                self.assertEqual(envelope.get("work_run_id"), "WRK-9999")
            broken = dict(envelope)
            broken["sha256"] = "0" * 64
            with self.assertRaises(ValueError):
                codec.decode_step(name, json.dumps(broken))
        for name in ("commercial_progress_projector", "bounce_sync"):
            self.assertEqual(codec.encode_step(name, raw), raw)

    def test_run_reference_survives_step_snapshot_compression(self):
        name="recalculate_today"
        raw=json.dumps(self.result,ensure_ascii=False)
        self.conn.execute("UPDATE worker_orchestrator_steps SET step_name=?,result_json=?",(name,raw))
        self.payload["steps"][0]["name"]=name
        ref=codec.encode(self.conn,"ORC-SYN",self.payload)
        self.conn.execute("UPDATE worker_orchestrator_steps SET result_json=?",(codec.encode_step(name,raw),))
        self.assertEqual(codec.decode(self.conn,"ORC-SYN",ref),self.payload)
        self.assertEqual(codec.decode(self.conn,"ORC-SYN",codec.encode(self.conn,"ORC-SYN",self.payload)),self.payload)
