"""Synthetic tests: prior-thread references are never new attachments."""
import unittest

import email_attachment_service as ATT


class AttachmentThreadIntentTests(unittest.TestCase):
    def audit(self, body, subject="Re: AO-B215 / AO-168"):
        return ATT.audit({"subject":subject,"body_text":body,
                          "attachments_json":"[]"})

    def test_quote_in_previous_outbound_mail_is_not_this_drafts_attachment(self):
        body = (
            "Dear buyer,\n\nHave you had a chance to review our quotation? "
            "Any questions about the accompanying COAs?\n\nBest regards, Sales\n"
            "\n------------------ Original Message ------------------\n"
            "From: Seller <sales@example.invalid>\n"
            "Subject: Re: AO-B215, Antioxidants AO-168\n"
            "> The COA documents are attached for your reference.\n"
        )
        result=self.audit(body)
        self.assertFalse(result["requested"])
        self.assertEqual(result["errors"],[])
        self.assertTrue(result["ok"])
        self.assertEqual(ATT.auto_select("Re: Quote",body)["attachments"],[])

    def test_quoted_thread_variants_are_excluded(self):
        past = "Please find attached the COA for AO-168."
        for divider in (
            "-----Original Message-----",
            "------ Forwarded Message ------",
            "Begin forwarded message:",
            "On Fri, 21 October 2026, Someone <a@example.invalid> wrote:",
            "From: Seller <sales@example.invalid>",
            "发件人：张先生",
        ):
            with self.subTest(divider=divider):
                result=self.audit("Current reply with no new files.\n\n"+
                                  divider+"\n"+past)
                self.assertFalse(result["requested"])
                self.assertEqual(result["errors"],[])

    def test_quoted_lines_without_header_do_not_trigger(self):
        result=self.audit("My reply.\n> Please find attached the AO-168 COA.\n"
                          "> Sent on October 21.\nThanks.")
        self.assertFalse(result["requested"])

    def test_past_attachments_in_current_paragraph_are_not_new_promises(self):
        for line in (
            "We attached the COA last week.",
            "Please refer to the attachments previously sent in our quotation.",
            "Please review the COA attached in the prior email.",
            "We already provided the COA in our last message.",
            "We do not attach a new COA in this follow-up.",
            "We can attach the COA if needed.",
            "Could you attach the COA to your reply?",
        ):
            with self.subTest(line=line):
                result=self.audit(line)
                self.assertFalse(result["requested"],line)
                self.assertEqual(result["errors"],[])

    def test_explicit_current_attachment_promises_warn_but_do_not_block(self):
        for line in (
            "Please find attached the COA for AO-168.",
            "We have attached the updated COA.",
            "Attached is the new COA for your approval.",
            "The COA is attached to this message.",
            "We are attaching the COA today.",
        ):
            with self.subTest(line=line):
                result=self.audit(line)
                self.assertTrue(result["requested"],line)
                self.assertIn("正文明确表示有附件，但当前邮件没有附件",
                              result["warnings"])
                self.assertEqual(result["errors"],[])
                self.assertTrue(result["ok"])

    def test_current_attachment_outranks_old_quote_and_reply_subject(self):
        result=self.audit(
            "Please find attached the revised COA for AO-168.\n"
            "\n-----Original Message-----\n"
            "> The old COA was attached last week.",
            subject="Re: Prior COA attached")
        self.assertTrue(result["requested"])
        self.assertIn("COA",result["doc_types"])
        self.assertTrue(result["ok"])
        self.assertIn("正文明确表示有附件，但当前邮件没有附件",
                      result["warnings"])

    def test_reply_subject_alone_does_not_claim_new_attachment(self):
        result=self.audit("Thank you for reviewing our quotation.",
                          subject="Re: COA attached")
        self.assertTrue(result["ok"])
        self.assertFalse(result["requested"])

    def test_missing_file_paths_still_block_even_without_current_promise(self):
        result=ATT.audit({"subject":"Follow-up",
                          "body_text":"Any feedback on the COA from last week?",
                          "attachments_json":'["/not-there/COA_missing.pdf"]'})
        self.assertTrue(any(x.startswith("附件不存在:") for x in result["errors"]))


if __name__=="__main__":
    unittest.main()
