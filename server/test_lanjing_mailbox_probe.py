"""Credential-safe mailbox probe never sends, creates queues or activates CRM."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location("lanjing_mail_probe", Path(__file__).resolve().parents[1] / "scripts/verify_lanjing_mailbox.py")
PROBE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PROBE)


class MailboxProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / ".private"
        self.cfg = {"MAIL_USER": "alex@lanjingchemical.com", "MAIL_PASS": "fixture-not-a-password",
                    "IMAP_HOST": "imap.hostinger.com", "SMTP_HOST": "smtp.hostinger.com",
                    "QUEUE_DB": str(PROBE.MAIL_ROOT / "lanjing_outbox.db")}
        self.config.write_text("\n".join(k + "=" + v for k, v in self.cfg.items()))
        self.config.chmod(0o600)

    def test_success_authenticates_without_send_or_activation(self):
        imap = MagicMock(); imap.list.return_value = ("OK", [b"INBOX", b"Sent"])
        smtp = MagicMock(); smtp.noop.return_value = (250, b"OK")
        with patch.object(PROBE, "_imap", return_value=imap), patch.object(PROBE, "_smtp", return_value=smtp):
            result = PROBE.verify(self.config)
        self.assertTrue(result["imap_authenticated"])
        self.assertTrue(result["smtp_authenticated"])
        self.assertFalse(result["sent"])
        self.assertFalse(result["activation_changed"])
        smtp.sendmail.assert_not_called(); smtp.send_message.assert_not_called()
        imap.select.assert_not_called(); imap.append.assert_not_called()
        self.assertNotIn("fixture-not-a-password", json.dumps(result))

    def test_old_sender_is_rejected_before_any_connection(self):
        with patch.object(PROBE, "dotenv_values", return_value={**self.cfg, "MAIL_USER": "alexli@luokechem.com"}), \
                patch.object(PROBE, "_imap") as imap, patch.object(PROBE, "_smtp") as smtp:
            self.assertFalse(PROBE.verify(self.config)["configuration_valid"])
            imap.assert_not_called(); smtp.assert_not_called()

    def test_auth_error_body_never_leaks(self):
        with patch.object(PROBE, "_imap", side_effect=RuntimeError("fixture-secret")), \
                patch.object(PROBE, "_smtp", side_effect=RuntimeError("fixture-secret")):
            result = PROBE.verify(self.config)
        self.assertEqual(result["imap_error"], "RuntimeError")
        self.assertNotIn("fixture-secret", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
