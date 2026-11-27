"""M6-71 locked Iris restart and attestation script tests, mock only.

Never invokes launchctl kickstart, Keychain or any SMTP network connection.
"""
from __future__ import annotations

import importlib.util
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


SCRIPT=Path(__file__).resolve().parents[1]/"scripts/m671_iris_locked_deployment.py"
spec=importlib.util.spec_from_file_location("m671_iris_locked_deployment_test",SCRIPT)
DEPLOY=importlib.util.module_from_spec(spec)
spec.loader.exec_module(DEPLOY)


class IrisLockedDeploymentTests(unittest.TestCase):
    def test_current_launchd_template_matches_actual_installed_source(self):
        self.assertTrue(DEPLOY._check_plist())
        self.assertIsNone(DEPLOY._source_locked())

    def test_fake_health_preflight_is_scoped_to_only_alex_and_iris(self):
        health={
            4192:{"mailbox_id":"alex@lanjingchemical.com",
                  "outbound_enabled":True},
            4193:{"mailbox_id":DEPLOY.IRIS,"outbound_enabled":False,
                  "read_only":True,"ok":True},
        }
        with (patch.object(DEPLOY,"_launch",return_value=("gui/501/"+DEPLOY.SERVICE,123,"")),
              patch.object(DEPLOY,"_get",side_effect=lambda port:health[port]),
              patch.object(DEPLOY,"_check_queued",return_value=0),
              patch.object(DEPLOY,"_snapshot_exists",return_value="dummy-backup")):
            result=DEPLOY.preflight()
        self.assertFalse(result["runtime_gate_loaded"])
        self.assertEqual(result["iris_jobs"],0)
        self.assertFalse(result["new_gateway_release_authorized"])

    def test_live_4193_wrong_sender_refuses_all_restarts(self):
        bad={4192:{"mailbox_id":"alex@lanjingchemical.com",
                    "outbound_enabled":True},
             4193:{"mailbox_id":"alex@lanjingchemical.com",
                    "outbound_enabled":False,"read_only":True,"ok":True}}
        with (patch.object(DEPLOY,"_launch",return_value=("gui/501/"+DEPLOY.SERVICE,123,"")),
              patch.object(DEPLOY,"_get",side_effect=lambda port:bad[port]),
              patch.object(DEPLOY,"_check_queued",return_value=0),
              patch.object(DEPLOY,"_snapshot_exists",return_value="dummy-backup")):
            with self.assertRaises(DEPLOY.DeploymentRefused):
                DEPLOY.preflight()

    def test_already_attested_does_not_restart(self):
        with patch.object(DEPLOY,"preflight",return_value={
            "ok":True,"runtime_gate_loaded":True,"previous_iris_pid":321}), patch.object(DEPLOY.subprocess,"run") as run:
            result=DEPLOY.deploy()
        self.assertEqual(result["status"],"already_attested")
        run.assert_not_called()

    def test_only_iris_launchd_kickstart_then_approved_live_attestation(self):
        target="gui/501/"+DEPLOY.SERVICE
        pre={"ok":True,"launchd_target":target,
             "previous_iris_pid":123,"runtime_gate_loaded":False}
        health={
          4192:{"mailbox_id":"alex@lanjingchemical.com",
                "outbound_enabled":True},
          4193:{"mailbox_id":DEPLOY.IRIS,
                "mail_gate_version":DEPLOY.VERSION,
                "outbound_enabled":False,"read_only":True,
                "m671_enqueue_release_enabled":False,
                "m670_smtp_release_enabled":False}}
        commands=[]
        def fake_run(args,**kwargs):
            commands.append(args)
            return subprocess.CompletedProcess(args,0,stdout="",stderr="")
        with (patch.object(DEPLOY,"preflight",return_value=pre),
              patch.object(DEPLOY,"_launch",return_value=(target,456,"")),
              patch.object(DEPLOY,"_get",side_effect=lambda port:health[port]),
              patch.object(DEPLOY,"_check_queued",return_value=0),
              patch.object(DEPLOY.subprocess,"run",side_effect=fake_run)):
            result=DEPLOY.deploy()
        self.assertEqual(commands,[
            ["/bin/launchctl","kickstart","-k",target]])
        self.assertEqual(result["status"],"live_dual_locked_attested")
        self.assertFalse(result["iris_outbound_enabled"])
        self.assertTrue(result["alex_4192_untouched"])

    def test_rejected_launchd_restart_does_not_try_other_services(self):
        target="gui/501/"+DEPLOY.SERVICE
        fake=Mock(returncode=1)
        with patch.object(DEPLOY,"preflight",return_value={
            "launchd_target":target,"runtime_gate_loaded":False}), patch.object(DEPLOY.subprocess,"run",return_value=fake) as run:
            with self.assertRaises(DEPLOY.DeploymentRefused):
                DEPLOY.deploy()
        run.assert_called_once()


if __name__=="__main__":
    unittest.main()
