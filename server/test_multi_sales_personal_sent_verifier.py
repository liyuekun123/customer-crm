import unittest
import multi_sales_sent_mime_digest as MIME
from unittest.mock import patch
import multi_sales_personal_sent_verifier as V

class SentVerifierTests(unittest.TestCase):
 def setUp(self):
  self.row={"id":"EML-FAKE-1","mailbox_account_id":"iris_fake","sales_owner_user_id":"u_iris",
   "to_addr":"buyer@example.test","cc":"","subject":"Fictional quote",
   "in_reply_to":"","references_json":"[]"}
  self.job={"smtp_message_id":"<fictional@example.test>"}
  self.item={"folder":"Sent","uid":"12","message_id":self.job["smtp_message_id"],
    "from":["Iris <iris@lanjingchemical.com>"],"to":["buyer@example.test"],
    "cc":[],"subject":"Fictional quote","in_reply_to":"","references":"","mime_evidence":MIME.approved_evidence({"body_text":"","body_html":""},[])}
  self.result={"ok":True,"status":"history_search","total_matches":1,"returned":1,
    "criterion":'HEADER Message-ID "<fictional@example.test>"',
    "truncated":False,"items":[self.item]}
 def verify(self):
  with patch.object(V.MAIL,"bound_mailbox",return_value={"address_normalized":"iris@lanjingchemical.com"}),\
       patch.object(V.DISPATCH,"history_search",return_value=self.result) as history,\
       patch.object(V.UNIFIED,"selected",return_value=False),\
       patch.object(V.ATTEST,"load_pin",return_value="synthetic"),\
       patch.object(V.ATTEST,"signing_required",return_value=True),\
       patch.object(V.SENT_ATTEST,"verify",side_effect=lambda data,**kw:data):
   proof=V.verify(None,self.row,self.job)
   history.assert_called_once_with(None,self.row,folder="Sent",
    criterion='HEADER Message-ID "<fictional@example.test>"',limit=3,receipt_nonce=unittest.mock.ANY)
   return proof
 def test_exact_match(self):
  self.assertEqual(self.verify()["mailbox_account_id"],"iris_fake")
 def test_duplicate_match(self):
  self.result["total_matches"]=2
  self.assertIsNone(self.verify())
 def test_wrong_sender(self):
  self.item["from"]=["alex@lanjingchemical.com"]
  self.assertIsNone(self.verify())
 def test_wrong_recipient(self):
  self.item["to"]=["other@example.test"]
  self.assertIsNone(self.verify())
 def test_wrong_cc(self):
  self.item["cc"]=["other@example.test"]
  self.assertIsNone(self.verify())
 def test_wrong_subject(self):
  self.item["subject"]="Tampered"
  self.assertIsNone(self.verify())
 def test_wrong_message_id(self):
  self.item["message_id"]="<other@example.test>"
  self.assertIsNone(self.verify())
 def test_wrong_search_criterion(self):
  self.result["criterion"]='HEADER Message-ID "<different@example.test>"'
  self.assertIsNone(self.verify())
 def test_missing_returned_count(self):
  self.result.pop("returned")
  self.assertIsNone(self.verify())
 def test_reference_substring_collision(self):
  self.row["references_json"]='["<id-1@example.test>"]'
  self.item["references"]="<id-11@example.test>"
  self.assertIsNone(self.verify())
 def test_reference_order_mismatch(self):
  self.row["references_json"]='["<first@example.test>","<second@example.test>"]'
  self.item["references"]="<second@example.test> <first@example.test>"
  self.assertIsNone(self.verify())
 def test_truncated(self):
  self.result["truncated"]=True
  self.assertIsNone(self.verify())
 def test_missing_uid(self):
  self.item["uid"]="bad"
  self.assertIsNone(self.verify())
 def test_unavailable(self):
  with patch.object(V.MAIL,"bound_mailbox",side_effect=OSError("offline")):
   self.assertIsNone(V.verify(None,self.row,self.job))
 def test_header_injection(self):
  self.job["smtp_message_id"]='bad" ALL'
  with patch.object(V.DISPATCH,"history_search") as history:
   self.assertIsNone(V.verify(None,self.row,self.job))
   history.assert_not_called()
 def test_sent_archive_tracking_pixel_stripped_still_verifies(self):
  pixel='<img src="https://track.lanjingchemical.com/o/DX-CpHmoUaFxSDX8YkqPR1cIBDZjVcWsu80e0tQsn0Y" width="1" height="1" alt="" style="display:none">'
  self.row["body_text"]="Hello"
  self.row["body_html"]=f"<div>Hello{pixel}</div>"
  self.item["mime_evidence"]=MIME.approved_evidence({"body_text":"Hello","body_html":"<div>Hello</div>"},[])
  self.assertEqual(self.verify()["mailbox_account_id"],"iris_fake")
  self.item["mime_evidence"]=MIME.approved_evidence({"body_text":"Hello","body_html":"<div>Tampered</div>"},[])
  self.assertIsNone(self.verify())
 def test_rfc2047_folded_subject_whitespace_still_verifies(self):
  self.row["subject"]="Re: Polymer stabiliser supply — Qingdao Lanjing"
  self.item["subject"]="Re: Polymer stabiliser supply  — Qingdao Lanjing"
  self.assertEqual(self.verify()["mailbox_account_id"],"iris_fake")
  self.item["subject"]="Re: Polymer stabiliser supply — Different Company"
  self.assertIsNone(self.verify())
if __name__=="__main__":unittest.main()
