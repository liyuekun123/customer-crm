import unittest

import email_reply_builder as ERB


class EmailReplyBuilderCidImageTests(unittest.TestCase):
    def _inbound(self, html: str):
        return {
            "from_name": "Customer",
            "from_addr": "customer@example.com",
            "to_json": '["alexli@luokechem.com"]',
            "received_at_bj": "2026-09-30 10:00:00",
            "subject": "Re: test",
            "body_text": "Customer text",
            "body_html": html,
        }

    def test_quoted_cid_images_are_removed_but_surrounding_text_remains(self):
        inbound = self._inbound(
            '<p>Before</p><img style="width:100px" src="cid:logo.123@example.com" border="0"><p>After</p>'
        )
        html = ERB.build_reply_html("Thanks", inbound)
        self.assertNotIn("cid:logo.123@example.com", html)
        self.assertNotIn('<img style="width:100px"', html)
        self.assertIn("Before", html)
        self.assertIn("After", html)

    def test_http_and_data_images_are_preserved(self):
        inbound = self._inbound(
            '<img src="https://example.com/logo.png"><img src="data:image/png;base64,AAAA">'
        )
        html = ERB.build_reply_html("Thanks", inbound)
        self.assertIn('src="https://example.com/logo.png"', html)
        self.assertIn('src="data:image/png;base64,AAAA"', html)

    def test_unquoted_cid_src_is_removed(self):
        inbound = self._inbound('<p>X</p><img alt="logo" src=cid:logo@example.com><p>Y</p>')
        html = ERB.build_reply_html("Thanks", inbound)
        self.assertNotIn("cid:logo@example.com", html)
        self.assertIn("X", html)
        self.assertIn("Y", html)

    def test_reply_uses_current_html_signature_and_clickable_links(self):
        inbound = self._inbound("<p>Customer text</p>")
        text = ERB.build_reply_body(
            "Thanks\n\nBest regards,\nAlex Li | Qingdao Luoke Chemical Co., Ltd.\n"
            "Email: alexli@luokechem.com\nWhatsApp: +86 13153268158 | Web: www.luokechem.com",
            inbound,
        )
        html = ERB.build_reply_html("Thanks", inbound)
        self.assertIn("Tel: +86 13153268158 | Web: www.luokechem.com", text)
        self.assertNotIn("WhatsApp: +86 13153268158", text)
        self.assertNotIn("Best regards", text)
        self.assertIn("Alex Li | Qingdao Luoke Chemical Co., Ltd.", html)
        self.assertIn('href="mailto:alexli@luokechem.com"', html)
        self.assertIn('href="https://www.luokechem.com/"', html)
        self.assertIn('src="https://luokechem.com/template/default/images/brand/luoke-email-signature.png"', html)


if __name__ == "__main__":
    unittest.main()
