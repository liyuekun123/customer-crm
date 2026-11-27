import os
import tempfile
import unittest
import json

import services as SV

import audit_contract_service as ACS
import db


class AuditContractServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="audit-contract-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_snapshot_is_read_only_and_enhanced_schema_is_ready(self):
        before = self.conn.total_changes
        out = ACS.snapshot(conn=self.conn)
        after = self.conn.total_changes
        self.assertEqual(before, after)
        self.assertTrue(out["read_only"])
        self.assertEqual(out["change_log"]["base_missing"], [])
        self.assertEqual(out["change_log"]["enhanced_missing"], [])
        self.assertTrue(out["requirements"]["worker_run_id"])
        self.assertTrue(out["requirements"]["source_evidence"])
        self.assertTrue(out["complete"])

    def test_audit_scope_persists_run_and_evidence(self):
        with SV.audit_scope(
            run_id="ORC-TEST-1",
            evidence={"orchestrator_step": "general_task_worker", "task_id": "TSK-X"},
        ):
            SV.log_change(
                self.conn,
                "tasks",
                "TSK-X",
                "status",
                "open",
                "done",
                reason="deterministic safe close",
                actor="task_worker",
            )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM change_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["worker_run_id"], "ORC-TEST-1")
        evidence = json.loads(row["evidence_json"])
        self.assertEqual(evidence["orchestrator_step"], "general_task_worker")
        self.assertEqual(evidence["task_id"], "TSK-X")

    def test_provider_outbox_schema_is_auditable(self):
        out = ACS.snapshot(conn=self.conn)
        for channel in ("email_outbox", "whatsapp_outbox"):
            item = out["provider_outbox"][channel]
            self.assertTrue(item["schema_ready"])
            self.assertEqual(item["missing_columns"], [])
            self.assertEqual(item["provider_rows"], 0)
            self.assertEqual(item["incomplete_rows"], 0)


if __name__ == "__main__":
    unittest.main()
