"""Sent search Ed25519 attestation integrity tests, synthetic keys only."""
import unittest
from unittest.mock import patch
import multi_sales_sent_attestation as S
import multi_sales_imap_attestation_m710 as M
from test_multi_sales_imap_attestation_m710 import seed

class SentAttestationTests(unittest.TestCase):
 def setUp(self):
  self.key=seed()
  self.public=M.public_key_b64(self.key)
  self.nonce=M.nonce()
  self.criterion='HEADER Message-ID "<fict@example.test>"'
  self.result={"ok":True,"status":"history_search","folder":"Sent",
   "total_matches":1,"items":[{"uid":"7","message_id":"<fict@example.test>"}]}
  self.params={"private_seed":self.key,"account_id":"iris_fake",
   "mailbox_id":"iris@lanjingchemical.com","nonce":self.nonce,
   "criterion":self.criterion}
 def signed(self):return S.sign(self.result,**self.params)
 def verified(self,data,**kwargs):
  args={"public_b64":self.public,"account_id":"iris_fake",
    "mailbox_id":"iris@lanjingchemical.com","nonce":self.nonce,
    "criterion":self.criterion}
  args.update(kwargs)
  return S.verify(data,**args)
 def test_signed_success(self):
  self.assertEqual(self.verified(self.signed()),self.result)
 def test_imap_criterion_crlf_injection_rejected(self):
  for suffix in ("\\r\\nALL","\\nOR ALL","\\rALL"):
   with self.subTest(suffix=suffix):
    args={**self.params,"criterion":self.criterion+suffix}
    with self.assertRaises(M.AttestationError):S.sign(self.result,**args)
 def test_imap_criterion_quote_injection_rejected(self):
  args={**self.params,"criterion":'HEADER Message-ID "<fict@example.test>" OR ALL'}
  with self.assertRaises(M.AttestationError):S.sign(self.result,**args)
 def test_unsigned_rejected(self):
  with self.assertRaises(M.AttestationError):self.verified(self.result)
 def test_tampered_result_rejected(self):
  data=self.signed();data["items"]=[]
  with self.assertRaises(M.AttestationError):self.verified(data)
 def test_wrong_account_rejected(self):
  with self.assertRaises(M.AttestationError):
   self.verified(self.signed(),account_id="alex_fake")
 def test_wrong_nonce_rejected(self):
  with self.assertRaises(M.AttestationError):
   self.verified(self.signed(),nonce=M.nonce())
 def test_wrong_search_rejected(self):
  with self.assertRaises(M.AttestationError):
   self.verified(self.signed(),criterion='HEADER Message-ID "<other@example.test>"')
 def test_wrong_key_rejected(self):
  with self.assertRaises(M.AttestationError):
   self.verified(self.signed(),public_b64=M.public_key_b64(seed()))
 def test_stale_rejected(self):
  with patch.object(S.time,"time",return_value=1000):
   data=self.signed()
  with patch.object(S.time,"time",return_value=2000):
   with self.assertRaises(M.AttestationError):self.verified(data)
if __name__=="__main__":unittest.main()
