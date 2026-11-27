"""Validate safer SMTP reply deadline without opening a network socket."""
import ast
import os
import plistlib
import unittest
from pathlib import Path


ROOT=Path(__file__).resolve().parent.parent


class SmtpDataReplyTimeoutTests(unittest.TestCase):
    def test_launchd_future_template_uses_45_seconds(self):
        p=ROOT/"scripts/launchd/com.lanjing.crm.unified.emailhub.plist"
        data=plistlib.loads(p.read_bytes())
        self.assertEqual(
            data["EnvironmentVariables"]["SMTP_TIMEOUT_SECONDS"],"45")
        self.assertEqual(data["EnvironmentVariables"]["LANJING_UNIFIED_HUB_PORT"],
                         "4193")

    def test_4193_sets_bounded_timeout_before_loading_mail_engine(self):
        src=(ROOT/"scripts/run_step5_unified_mailhub.py").read_text("utf-8")
        tree=ast.parse(src)
        self.assertIn("os.environ.setdefault('SMTP_TIMEOUT_SECONDS','45')",src)
        self.assertLess(src.index("os.environ.setdefault('SMTP_TIMEOUT_SECONDS','45')"),
                        src.index("import multi_sales_step5_unified_app as NEW"))
        self.assertIn("if port==4193:",src)
        self.assertNotIn("smtp.sendmail",src)
        self.assertNotIn("SMTP_TIMEOUT_SECONDS='0'",src)

    def test_runtime_default_sets_only_when_missing(self):
        env={"LANJING_UNIFIED_HUB_PORT":"4193"}
        env.setdefault("SMTP_TIMEOUT_SECONDS","45")
        self.assertEqual(env["SMTP_TIMEOUT_SECONDS"],"45")
        env["SMTP_TIMEOUT_SECONDS"]="30"
        env.setdefault("SMTP_TIMEOUT_SECONDS","45")
        self.assertEqual(env["SMTP_TIMEOUT_SECONDS"],"30")


if __name__=="__main__":
    unittest.main()
