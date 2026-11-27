import unittest

from fastapi import HTTPException
import router_email as RE


class ThreadedFollowupQuoteGuardTests(unittest.TestCase):
    def test_plain_non_threaded_draft_does_not_require_quote(self):
        RE._ensure_visible_reply_quote(None, {
            "reply_to_inbound_id": None,
            "in_reply_to": None,
            "body_text": "Hello",
            "body_html": None,
        })

    def test_outbound_thread_followup_requires_visible_quote(self):
        with self.assertRaises(HTTPException) as cm:
            RE._ensure_visible_reply_quote(None, {
                "reply_to_inbound_id": None,
                "in_reply_to": "<parent@example.com>",
                "references_json": '["<parent@example.com>"]',
                "body_text": "Follow-up only, no quoted parent",
                "body_html": None,
            })
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("In-Reply-To / References", str(cm.exception.detail))

    def test_outbound_thread_followup_with_visible_quote_passes(self):
        RE._ensure_visible_reply_quote(None, {
            "reply_to_inbound_id": None,
            "in_reply_to": "<parent@example.com>",
            "references_json": '["<parent@example.com>"]',
            "body_text": "Follow-up\n\n------------------ Original Message ------------------\n> Prior message",
            "body_html": None,
        })


if __name__ == "__main__":
    unittest.main()
