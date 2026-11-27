import unittest
from unittest.mock import patch
import reply_draft_adapter_service as S

class Conn:
    def __init__(self, task_type="reply_prepare_quote", existing=None):
        self.task_type=task_type; self.updated=False; self.existing=existing or []
    def execute(self, sql, args=()):
        class R:
            def __init__(self, row): self.row=row
            def fetchone(self): return self.row
            def fetchall(self): return self.row if isinstance(self.row,list) else []
        if "FROM tasks" in sql:
            return R({"id":"TSK-X","customer_id":"CUS-X","status":"open","task_type":self.task_type,"source_event_id":"EVT-X","event_id":"EVT-X"})
        if "FROM email_inbound" in sql: return R({"id":"INB-X","customer_id":"CUS-X","event_id":"EVT-X"})
        if "WHERE reply_to_inbound_id" in sql: return R(self.existing)
        if "FROM email_outbox" in sql: return R({"id":"EML-X","status":"awaiting_approval","approval_status":"awaiting_approval","task_id":None})
        if "UPDATE email_outbox" in sql: self.updated=True; return R(None)
        raise AssertionError(sql)

class TestReplyDraftAdapter(unittest.TestCase):
    def route(self, action="prepare_quote", event_id="EVT-X", authoritative=True):
        return {"authoritative_candidate":authoritative,"evidence_level":"customer_inbound","next_action":action,"source_event_id":event_id}

    @patch.dict("os.environ", {"POLICY_V2_REPLY_DRAFT_ENABLED":"1"})
    @patch.object(S.ROUTER,"route_customer")
    @patch.object(S.EAIS,"analyze_inbound",return_value={"status":"analyzed","reply_outbox_id":"EML-X"})
    def test_quote_routes_only_to_approval_gated_draft(self, analyze, route):
        route.return_value=self.route()
        c=Conn(); out=S.generate_for_task(c,"TSK-X")
        self.assertEqual(out["outbox_status"],"awaiting_approval")
        self.assertTrue(out["approval_required"]); self.assertTrue(c.updated)
        analyze.assert_called_once_with(c,"INB-X",create_draft=True,actor="policy_v2_worker")

    @patch.dict("os.environ", {"POLICY_V2_REPLY_DRAFT_ENABLED":"1"})
    def test_unknown_route_fails_closed(self):
        out=S.generate_for_task(Conn("reply_review"),"TSK-X")
        self.assertEqual(out["block_reason"],"unsupported_reply_route")

    @patch.dict("os.environ", {"POLICY_V2_REPLY_DRAFT_ENABLED":"1"})
    @patch.object(S.ROUTER,"route_customer")
    @patch.object(S.EAIS,"analyze_inbound")
    def test_existing_sent_reply_is_idempotent(self, analyze, route):
        route.return_value=self.route()
        c=Conn(existing=[{"id":"EML-OLD","status":"sent","approval_status":"approved","task_id":"TSK-OLD"}])
        out=S.generate_for_task(c,"TSK-X")
        self.assertEqual(out["status"],"already_handled")
        self.assertEqual(out["outbox_id"],"EML-OLD")
        analyze.assert_not_called()

    def test_feature_flag_defaults_closed(self):
        with patch.dict("os.environ", {}, clear=True):
            out=S.generate_for_task(Conn(),"TSK-X")
        self.assertEqual(out["block_reason"],"policy_v2_reply_draft_disabled")
        self.assertTrue(out["requires_human"])

    @patch.dict("os.environ", {"POLICY_V2_REPLY_DRAFT_ENABLED":"1"})
    @patch.object(S.ROUTER,"route_customer")
    @patch.object(S.EAIS,"analyze_inbound")
    def test_stale_source_event_fails_closed(self, analyze, route):
        route.return_value=self.route(event_id="EVT-NEW")
        out=S.generate_for_task(Conn(),"TSK-X")
        self.assertEqual(out["block_reason"],"reply_route_event_mismatch")
        analyze.assert_not_called()

if __name__ == "__main__": unittest.main()
