"""No username-specific signature policy; synthetic MIME & closing checks.

Never opens production SQLite or invokes an external sender.
"""
from __future__ import annotations

import unittest
import ast
from pathlib import Path
from unittest.mock import patch

import email_outbox_service as EOS
import email_signature_service as SIG
import luoke_business_context as BRAND
import multi_sales_mailbox as MAIL


class SignedMailboxClosingParityTests(unittest.TestCase):
    def test_all_production_approval_paths_supply_signature_db_connection(self):
        modules=(
            "lanjing_verified_research_outreach_service.py",
            "prospect_first_touch_v2_worker.py",
            "lanjing_parallel_named_contact_service.py",
            "lanjing_development_activation_service.py",
            "lanjing_stale_relationship_draft_repair.py",
            "email_cancelled_job_replacement.py",
            "router_email.py",
        )
        for filename in modules:
            with self.subTest(filename=filename):
                tree=ast.parse((Path(__file__).parent/filename).read_text())
                calls=[node for node in ast.walk(tree) if isinstance(node,ast.Call)
                       and isinstance(node.func,ast.Attribute)
                       and node.func.attr=="outbound_closing_errors"]
                self.assertTrue(calls)
                for call in calls:
                    self.assertTrue(len(call.args)>=2 or any(
                        k.arg=="conn" for k in call.keywords))

    def setUp(self):
        brand=patch.object(BRAND,"PUBLIC_BRAND","lanjing")
        brand.start()
        self.addCleanup(brand.stop)

    def test_every_bound_mailbox_uses_its_own_signature_in_both_alternatives(self):
        for role,owner in (("admin","usr_alex"),("sales","usr_mock_sales"),
                           ("sales","usr_mock_second")):
            with self.subTest(role=role,owner=owner):
                signature=f"{role.title()} Synthetic\nQingdao Lanjing Chemical\nEmail: {owner}@example.test"
                html=SIG.render_signature_html(signature,True,
                                               logo_url=SIG.LANJING_LOGO_URL)
                row={"mailbox_account_id":"mail_"+owner,
                     "sales_owner_user_id":owner,
                     "body_text":"Hello fictional customer\n\nBest regards,\n\n"+signature,
                     "body_html":"<p>Hello fictional customer</p><p>Best regards,</p>"+html}
                with patch.object(MAIL,"signature_snapshot",return_value={
                    "signature_text":signature,"signature_html":html}) as sig:
                    self.assertEqual(EOS.outbound_closing_errors(row,conn=object()),[])
                    sig.assert_called_once_with(unittest.mock.ANY,row["mailbox_account_id"])
                    self.assertEqual(EOS.outbound_closing_errors(row,conn=None),
                                     ["缺少本人邮箱签名核验数据库连接"])
                    altered={**row,"body_text":row["body_text"].replace(signature,"Unverified Footer")}
                    self.assertTrue(EOS.outbound_closing_errors(altered,conn=object()))
                    altered={**row,"body_html":row["body_html"].replace(html,"<p>Unverified</p>")}
                    self.assertTrue(EOS.outbound_closing_errors(altered,conn=object()))

    def test_accountless_legacy_uses_existing_default_path(self):
        row={"sales_owner_user_id":"usr_alex","mailbox_account_id":None,
             "body_text":"Hello fictional customer\n\nBest regards,",
             "body_html":"<p>Hello fictional customer</p><p>Best regards,</p>"}
        with patch.object(MAIL,"signature_snapshot",
                          side_effect=AssertionError("No personal lookup on legacy row")):
            self.assertEqual(EOS.outbound_closing_errors(row,conn=None),[])


if __name__=="__main__":
    unittest.main()
