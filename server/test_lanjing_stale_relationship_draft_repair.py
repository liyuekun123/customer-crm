"""Tests for stale personal-history draft correction without editing human text."""
import unittest
from unittest.mock import patch

import lanjing_personal_continuity as CONT
import lanjing_stale_relationship_draft_repair as REPAIR
import luoke_business_context as LBC


class RelationshipDraftRepairTests(unittest.TestCase):
    def test_old_generated_template_identifiable_but_manual_edits_are_not(self):
        with (patch.object(LBC,"PUBLIC_BRAND","lanjing"),
              patch.object(LBC,"EMAIL_SIGNATURE_TEXT","Alex Li | Lanjing"),
              patch.object(LBC,"EMAIL_SIGNATURE_HTML","<table>Alex Li | Lanjing</table>")):
            copy=CONT.copy_for_customer(
                {"stage":"replied","has_personal_relationship":True,
                 "recipient_replied":False},
                "NRJ General Contact",["AO-1010","AO-168","BDP"]
            )
            body=LBC.ensure_email_signature(copy["body"])
            original={"subject":copy["subject"],"body_text":body,
                      "body_html":LBC.ensure_email_html_signature(body)}
            metadata={"continuity_stage":"replied"}
            contact={"name":"NRJ General Contact"}
            codes=["AO-1010","AO-168","BDP"]
            self.assertTrue(REPAIR._original_template_matches(original,metadata,contact,codes))
            for updated in (
                {**original,"subject":original["subject"]+" revised"},
                {**original,"body_text":body+" extra"},
                {**original,"body_html":original["body_html"]+" extra"},
            ):
                self.assertFalse(REPAIR._original_template_matches(updated,metadata,contact,codes))

    def test_weak_contact_returns_genuine_new_supplier_intro(self):
        copy=CONT.copy_for_customer(
            {"stage":"first_touch","has_personal_relationship":False},
            "NRJ General Contact",["AO-1010","AO-168","BDP"]
        )
        self.assertNotIn("Luoke",copy["body"])
        self.assertIn("Lanjing",copy["body"])
        self.assertIn("BDP",copy["body"])
        self.assertIn("Best regards,",copy["body"])


if __name__=="__main__":
    unittest.main()
