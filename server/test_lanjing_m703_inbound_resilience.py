"""M7-03b: inbound bridge one-time zero-effect retry is fail-closed."""
import unittest
from unittest.mock import patch
import worker_orchestrator_service as ORCH


class InboundBridgeTransientRetryTests(unittest.TestCase):
    @staticmethod
    def refused(**overrides):
        return {"ok":False, "error":"Email MCP rejected request: [Errno 61] Connection refused",
                "checked":0,"applied":0, **overrides}

    def test_zero_effect_connection_refused_recovers_once(self):
        with patch.object(ORCH.EMAIL_RESULT_SYNC,"sync_all",return_value={"ok":True}),\
             patch.object(ORCH.EMAIL_REPLY_SYNC,"sync_once",side_effect=[
                 self.refused(),{"ok":True,"checked":2,"applied":1}]) as sync,\
             patch.object(ORCH.time,"sleep") as pause:
            result=ORCH._step_inbound_sync(5)
        self.assertTrue(result["ok"])
        self.assertTrue(result["connection_refused_retry_recovered"])
        self.assertEqual(result["inbound"]["checked"],2)
        self.assertEqual(sync.call_count,2)
        pause.assert_called_once_with(2.0)

    def test_second_connection_refusal_remains_fail_closed(self):
        with patch.object(ORCH.EMAIL_RESULT_SYNC,"sync_all",return_value={"ok":True}),\
             patch.object(ORCH.EMAIL_REPLY_SYNC,"sync_once",side_effect=[
                 self.refused(),self.refused()]) as sync,\
             patch.object(ORCH.time,"sleep") as pause:
            with self.assertRaises(ORCH.OrchestratorStepError):
                ORCH._step_inbound_sync(3)
        self.assertEqual(sync.call_count,2)
        pause.assert_called_once_with(2.0)

    def test_partial_import_must_not_retry_or_continue(self):
        failed=self.refused(applied=1)
        with patch.object(ORCH.EMAIL_RESULT_SYNC,"sync_all",return_value={"ok":True}),\
             patch.object(ORCH.EMAIL_REPLY_SYNC,"sync_once",return_value=failed) as sync,\
             patch.object(ORCH.time,"sleep") as pause:
            with self.assertRaises(ORCH.OrchestratorStepError):
                ORCH._step_inbound_sync(3)
        sync.assert_called_once()
        pause.assert_not_called()

    def test_other_mcp_error_must_not_retry(self):
        failed={"ok":False,"checked":0,"applied":0,"error":"mailbox authorization denied"}
        with patch.object(ORCH.EMAIL_RESULT_SYNC,"sync_all",return_value={"ok":True}),\
             patch.object(ORCH.EMAIL_REPLY_SYNC,"sync_once",return_value=failed) as sync,\
             patch.object(ORCH.time,"sleep") as pause:
            with self.assertRaises(ORCH.OrchestratorStepError):
                ORCH._step_inbound_sync(3)
        sync.assert_called_once()
        pause.assert_not_called()

    def test_nominal_sync_has_no_extra_transport_poll(self):
        with patch.object(ORCH.EMAIL_RESULT_SYNC,"sync_all",return_value={"ok":True}),\
             patch.object(ORCH.EMAIL_REPLY_SYNC,"sync_once",return_value={"ok":True,"checked":1,"applied":0}) as sync,\
             patch.object(ORCH.time,"sleep") as pause:
            result=ORCH._step_inbound_sync(3)
        self.assertTrue(result["ok"])
        self.assertFalse(result["connection_refused_retry_recovered"])
        sync.assert_called_once()
        pause.assert_not_called()


if __name__=="__main__":
    unittest.main()
