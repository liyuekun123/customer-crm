"""Synthetic-only P3 receipt triage; no live Provider execution or business changes."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import communication_v2_receipt_triage as TRIAGE
import provider_result_receipt as RECEIPT


class ReadOnlyProviderReceiptTriageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="comm-v2-triage-")
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/"provider_receipts"
        self.conn=sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript("""
          CREATE TABLE tasks(id TEXT PRIMARY KEY, status TEXT,
                              processing_state TEXT);
          CREATE TABLE provider_call_audit(id TEXT PRIMARY KEY,
             crm_task_id TEXT,task_name TEXT,status TEXT,error TEXT,
             receipt_source TEXT,receipt_id TEXT,created_at TEXT);
          CREATE TABLE email_outbox(id TEXT PRIMARY KEY,task_id TEXT,status TEXT);
        """)
        for task,st,state in (("TSK-FROZEN","open","loop_frozen"),
                              ("TSK-DONE","done","done"),
                              ("TSK-READY","open","awaiting_sent_followup_review"),
                              ("TSK-SENT","open","awaiting_sent_followup_review"),
                              ("TSK-ORPHAN","open","awaiting_sent_followup_review"),
                              ("TSK-OUT","open","awaiting_sent_followup_review")):
            self.conn.execute("INSERT INTO tasks VALUES(?,?,?)",(task,st,state))
        self.conn.commit()

    def _audit(self,task,source="deduplicated_no_call",status="failed",
               error="Previous Provider call has uncertain receipt; manual verification required",
               receipt=None):
        n=self.conn.execute("SELECT COUNT(*) FROM provider_call_audit").fetchone()[0]+1
        self.conn.execute("INSERT INTO provider_call_audit VALUES(?,?,?,?,?,?,?,?)",
             ("AUD-"+str(n),task,TRIAGE.FOLLOWUP_TASK,status,error,source,receipt,
              "2026-11-05 10:00:00"))
        self.conn.commit()

    def _receipt(self,letter, *,status="running",age_minutes=60,live=False,
                 result=False):
        key=letter*64
        path,data,label=RECEIPT.reserve(self.root,key,
                           schema={"type":"object","required":["result"]},
                           max_bytes=50000)
        if status=="completed":
            RECEIPT.commit(path,{"result":"synthetic-only"})
        else:
            meta=json.loads((path/"state.json").read_text())
            meta["created_at"]=(dt.datetime.now(dt.timezone.utc)-
                 dt.timedelta(minutes=age_minutes)).isoformat()
            if not live:meta.pop("owner_pid",None)
            (path/"state.json").write_text(json.dumps(meta))
            if status=="uncertain":RECEIPT.uncertain(path,"synthetic-uncertain")
            if result:
                (path/"cli_result.json").write_text(json.dumps({"result":"synthetic-only"}))
        return key[:20]

    def test_frozen_task_cannot_authorize_retry_even_when_orphan_is_confirmable(self):
        rid=self._receipt("a",age_minutes=90)
        self._audit("TSK-FROZEN",receipt=rid)
        before=self.conn.total_changes
        out=TRIAGE.assess_task(self.conn,self.root,"TSK-FROZEN")
        self.assertEqual(out["decision"],"loop_frozen_requires_review")
        self.assertEqual(out["orphan_review_candidate_count"],1)
        self.assertEqual(out["allowed_action"],"no_new_paid_call")
        self.assertEqual(before,self.conn.total_changes)

    def test_done_task_with_old_uncertain_receipt_is_terminal(self):
        rid=self._receipt("b",status="uncertain")
        self._audit("TSK-DONE",receipt=rid)
        out=TRIAGE.assess_task(self.conn,self.root,"TSK-DONE")
        self.assertEqual(out["decision"],"terminal_task_do_not_requeue")
        self.assertEqual(out["allowed_action"],"no_new_paid_call")

    def test_existing_outbox_takes_priority_over_orphan_state(self):
        rid=self._receipt("c")
        self._audit("TSK-OUT",receipt=rid)
        self.conn.execute("INSERT INTO email_outbox VALUES('EML-FAKE','TSK-OUT','awaiting_approval')")
        self.conn.commit()
        out=TRIAGE.assess_task(self.conn,self.root,"TSK-OUT")
        self.assertEqual(out["decision"],"existing_outbox_do_not_duplicate")

    def test_saved_output_candidate_never_authorizes_paid_call(self):
        rid=self._receipt("d",status="uncertain",result=True)
        self._audit("TSK-READY",receipt=rid)
        out=TRIAGE.assess_task(self.conn,self.root,"TSK-READY")
        self.assertEqual(out["decision"],"stored_output_needs_schema_verification")
        self.assertEqual(out["allowed_action"],"no_new_paid_call")
        self.assertEqual(out["stored_output_candidate_count"],1)

    def test_orphan_requires_owner_review_not_inferred_permission(self):
        rid=self._receipt("e",age_minutes=90)
        self._audit("TSK-ORPHAN",receipt=rid)
        out=TRIAGE.assess_task(self.conn,self.root,"TSK-ORPHAN")
        self.assertEqual(out["decision"],"orphan_no_output_owner_review_required")
        self.assertEqual(out["allowed_action"],"no_new_paid_call")

    def test_aggregate_does_not_contain_customer_or_task_ids(self):
        a=self._receipt("f",status="uncertain")
        self._audit("TSK-FROZEN",receipt=a)
        self._audit("TSK-FROZEN",receipt=a)
        self._audit("TSK-DONE",receipt=a)
        before=self.conn.total_changes
        result=TRIAGE.summarize(self.conn,self.root)
        self.assertEqual(result["affected_distinct_tasks"],2)
        self.assertEqual(result["attempts"]["deduplicated_failed_attempts"],3)
        self.assertEqual(result["send_permission"],"none")
        self.assertEqual(before,self.conn.total_changes)
        raw=json.dumps(result)
        self.assertNotIn("TSK-",raw)
        self.assertNotIn("AUD-",raw)
        self.assertNotIn("CUS-",raw)

    def test_unknown_receipt_does_not_trigger_paid_request(self):
        self._audit("TSK-READY",receipt=None)
        out=TRIAGE.assess_task(self.conn,self.root,"TSK-READY")
        self.assertEqual(out["decision"],"no_receipt_proof_hold")
        self.assertEqual(out["allowed_action"],"no_new_paid_call")

    def test_eight_named_receipt_contract_scenarios_are_all_synthetic(self):
        path=Path(__file__).parent/"fixtures"/"communication_v2_receipt_scenarios.json"
        spec=json.loads(path.read_text())
        self.assertEqual(len(spec["cases"]),8)
        self.assertEqual({c["id"] for c in spec["cases"]},
                         {"R"+str(i).zfill(2) for i in range(1,9)})
        self.assertTrue(all(x["synthetic"] and not x["requires_new_paid_call"]
                            for x in spec["cases"]))

    def test_error_categories_stable(self):
        self.assertEqual(TRIAGE.classify_failure(
          "Previous Provider call has uncertain receipt; explicit owner retry confirmation required"),
          "uncertain_owner_confirmation")
        self.assertEqual(TRIAGE.classify_failure(
          "Identical Provider request already in flight or interrupted; no new call"),
          "same_request_in_flight")


if __name__=="__main__":
    unittest.main()
