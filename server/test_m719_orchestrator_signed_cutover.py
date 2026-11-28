"""M719: real orchestrator step code, fake signed scan and zero IMAP I/O."""
import os
import sqlite3
import unittest
from unittest.mock import patch

import worker_orchestrator_service as ORC


class SignedCutoverStepTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"mail_alex_lanjing",
        })
        env.start();self.addCleanup(env.stop)
        for obj,name,value in (
            (ORC.SCOPE,"active_company","LANJING"),
            (ORC.SIGNED_CUTOVER,"legacy_scanner_frozen",True),
            (ORC.SIGNED_CUTOVER,"assess",{"ok":True,"reasons":[]}),
            (ORC.SIGNED_HEALTH,"audit",{"healthy":True,"findings":[]}),
            (ORC,"get_conn",lambda:sqlite3.connect(":memory:")),
            (ORC.EMAIL_RESULT_SYNC,"sync_all",{"ok":True,"jobs":0}),
        ):
            context=(patch.object(obj,name,return_value=value)
                     if not callable(value) else patch.object(obj,name,side_effect=value))
            context.start();self.addCleanup(context.stop)
        old_reply=patch.object(ORC.EMAIL_REPLY_SYNC,"sync_once",
                               side_effect=AssertionError("legacy reply must not scan"))
        old_bounce=patch.object(ORC.EMAIL_BOUNCE_SYNC,"sync_once",
                                side_effect=AssertionError("legacy bounce must not scan"))
        self.old_reply=old_reply.start();self.old_bounce=old_bounce.start()
        self.addCleanup(old_reply.stop);self.addCleanup(old_bounce.stop)

    def test_signed_workers_healthy_old_replies_and_bounces_are_not_invoked(self):
        reply=ORC._step_inbound_sync(5)
        bounce=ORC._step_bounce_sync(5)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["legacy_imap_not_invoked"])
        self.assertEqual(reply["inbound"]["skipped"],"m715_legacy_scanner_retired")
        self.assertTrue(bounce["ok"])
        self.assertEqual(bounce["stream"],"bounces")
        self.old_reply.assert_not_called()
        self.old_bounce.assert_not_called()

    def test_missing_real_signed_worker_health_stops_commercial_cycle(self):
        with patch.object(ORC.SIGNED_HEALTH,"audit",return_value={
            "healthy":False,"findings":["Alex_replies_signed_worker_not_recently_healthy"]
        }):
            with self.assertRaises(ORC.OrchestratorStepError):
                ORC._step_inbound_sync(4)
            with self.assertRaises(ORC.OrchestratorStepError):
                ORC._step_bounce_sync(4)
        self.old_reply.assert_not_called()
        self.old_bounce.assert_not_called()

    def test_missing_activation_configuration_never_resumes_legacy_reader(self):
        with patch.dict(os.environ,{
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":""
        }):
            with self.assertRaises(ORC.OrchestratorStepError):
                ORC._step_inbound_sync(3)
        self.old_reply.assert_not_called()

    def test_4193_shared_outage_blocks_even_with_recent_signed_scans(self):
        import mailbox_health_scope as MHS
        with patch.dict(os.environ,{
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
            "LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED":"1",
            "EMAIL_MCP_HTTP_URL":"http://127.0.0.1:4193",
        }), patch.object(MHS,"live_hub_health",return_value={"ok":False}), \
             patch.object(ORC.SIGNED_HEALTH,"audit",side_effect=AssertionError("shared outage must stop first")):
            for fn in (ORC._step_inbound_sync,ORC._step_bounce_sync):
                with self.assertRaises(ORC.OrchestratorStepError) as exc:fn(2)
                self.assertEqual(exc.exception.result["error"],"unified 4193 shared business health unavailable")
        self.old_reply.assert_not_called()
        self.old_bounce.assert_not_called()

    def test_new_4193_cutover_does_not_require_retired_m715_flag(self):
        import mailbox_health_scope as MHS
        with patch.object(MHS,"live_hub_health",return_value={
            "ok":True,"runtime_policy_current":True,
            "scheduler_paused_for_policy_reload":False,"signed_control_ready":True,
            "account_isolated":True,"service":"lanjing-unified-email-hub"}), patch.dict(os.environ,{
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"",
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
            "LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED":"1",
            "EMAIL_MCP_HTTP_URL":"http://127.0.0.1:4193",
        }), patch.object(ORC.SIGNED_CUTOVER,"assess",
                        side_effect=AssertionError("retired 4192 assess must not run")), \
             patch.object(ORC.SIGNED_HEALTH,"audit",
                          return_value={"healthy":True,"findings":[]}) as audit:
            result=ORC._step_inbound_sync(2)
        self.assertTrue(result["ok"])
        self.assertEqual(result["inbound"]["source"],
                         "unified_4193_signed_inbound_worker")
        self.assertFalse(audit.call_args.kwargs["require_legacy_handoff"])
        self.old_reply.assert_not_called()

    def test_unified_4193_stale_signed_scan_stays_fail_closed(self):
        import mailbox_health_scope as MHS
        with patch.object(MHS,"live_hub_health",return_value={
            "ok":True,"runtime_policy_current":True,
            "scheduler_paused_for_policy_reload":False,"signed_control_ready":True,
            "account_isolated":True,"service":"lanjing-unified-email-hub"}), patch.dict(os.environ,{
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"",
            "LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED":"1",
            "LANJING_4193_STEP4_INBOUND_TRANSPORT_ENABLED":"1",
            "EMAIL_MCP_HTTP_URL":"http://127.0.0.1:4193",
        }), patch.object(ORC.SIGNED_HEALTH,"audit",
            return_value={"healthy":False,"findings":[
                "Alex_replies_signed_worker_not_recently_healthy"]}):
            with self.assertRaises(ORC.OrchestratorStepError):
                ORC._step_inbound_sync(2)
        self.old_reply.assert_not_called()

    def test_paused_automation_uses_signed_health_not_legacy_scanner(self):
        with patch.object(ORC.WHATSAPP_RESULT_SYNC,"sync_all",
                          return_value={"ok":True}),patch.object(
            ORC.WHS,"sync_known_inbound",return_value={"ok":True}):
            result=ORC._paused_passive_sync_once()
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["email_inbound"]["stream"],"replies")
        self.assertEqual(result["email_bounce"]["stream"],"bounces")
        self.old_reply.assert_not_called()
        self.old_bounce.assert_not_called()

    def test_paused_inbound_unhealthy_is_reported_as_not_ok(self):
        with patch.object(ORC.SIGNED_HEALTH,"audit",return_value={
            "healthy":False,"findings":["Iris_bounces_signed_worker_not_recently_healthy"]
        }),patch.object(ORC.WHATSAPP_RESULT_SYNC,"sync_all",
                          return_value={"ok":True}),patch.object(
            ORC.WHS,"sync_known_inbound",return_value={"ok":True}):
            result=ORC._paused_passive_sync_once()
        self.assertFalse(result["ok"])
        self.assertFalse(result["email_inbound"]["ok"])
        self.old_reply.assert_not_called()
        self.old_bounce.assert_not_called()


if __name__=="__main__":unittest.main()
