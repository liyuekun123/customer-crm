import unittest
from email.message import EmailMessage
import multi_sales_sent_mime_digest as D

class MimeDigestTests(unittest.TestCase):
 def message(self,body="Hello",attachment=b"fake pdf"):
  msg=EmailMessage()
  msg["From"]="iris@lanjingchemical.com"
  msg["To"]="buyer@example.test"
  msg["Subject"]="Fictional"
  msg.set_content(body)
  msg.add_alternative("<p>Hello</p>",subtype="html")
  msg.add_attachment(attachment,maintype="application",subtype="pdf",filename="TDS.pdf")
  return msg.as_bytes()
 def test_text_html_attachment(self):
  data=D.digest(self.message())
  self.assertEqual(data["body_text"],"Hello\n")
  self.assertEqual(data["body_html"],"<p>Hello</p>\n")
  self.assertEqual(data["attachments"][0]["size"],8)
 def test_modified_body_detectable(self):
  self.assertNotEqual(D.digest(self.message())["body_text"],D.digest(self.message("Changed"))["body_text"])
 def test_modified_attachment_detectable(self):
  a=D.digest(self.message())["attachments"]
  b=D.digest(self.message(attachment=b"changed"))["attachments"]
  self.assertNotEqual(a,b)
 def test_oversized_rejected(self):
  with self.assertRaises(D.MimeEvidenceError):D.digest(b"x"*(D.MAX_MIME_BYTES+1))
 def test_empty_rejected(self):
  with self.assertRaises(D.MimeEvidenceError):D.digest(b"")
 def test_duplicate_body_rejected(self):
  msg=EmailMessage();msg.make_mixed()
  for body in ("a","b"):
   part=EmailMessage();part.set_content(body);msg.attach(part)
  with self.assertRaises(D.MimeEvidenceError):D.digest(msg.as_bytes())
 def test_crlf_in_approved_html_matches_physical_sent_digest(self):
  text="First line\r\nSecond line"
  html="<html><body>First line\r\nSecond line</body></html>"
  msg=EmailMessage()
  msg.set_content(text)
  msg.add_alternative(html,subtype="html")
  signed_sent=D.evidence(msg.as_bytes())
  expected=D.approved_evidence({"body_text":text,"body_html":html},[])
  self.assertEqual(signed_sent,expected)
  self.assertNotEqual(expected["body_html_sha256"],
                      D.approved_evidence({"body_text":text,
                       "body_html":html.replace("Second","Changed")},[])
                       ["body_html_sha256"])
 def test_sent_archive_pixel_stripped_html_matches_and_other_edits_fail(self):
  pixel='<img src="https://track.lanjingchemical.com/o/DX-CpHmoUaFxSDX8YkqPR1cIBDZjVcWsu80e0tQsn0Y" width="1" height="1" alt="" style="display:none">'
  logo='<img src="https://lanjingchemical.com/logo.png" width="184" height="58">'
  row={"body_text":"Hello","body_html":f"<div>Hello{logo}{pixel}</div>"}
  stripped_msg=EmailMessage()
  stripped_msg.set_content("Hello")
  stripped_msg.add_alternative(f"<div>Hello{logo}</div>",subtype="html")
  actual_stripped=D.evidence(stripped_msg.as_bytes())
  self.assertTrue(D.approved_evidence_matches(actual_stripped,row,[]))
  tampered_msg=EmailMessage()
  tampered_msg.set_content("Hello")
  tampered_msg.add_alternative("<div>Hello</div>",subtype="html")
  self.assertFalse(D.approved_evidence_matches(D.evidence(tampered_msg.as_bytes()),row,[]))
if __name__=="__main__":unittest.main()
