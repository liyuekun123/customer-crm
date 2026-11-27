"""Focused single-session Sent collector safety tests; no network."""
import unittest
from email.message import EmailMessage
from email import policy
from types import SimpleNamespace
import multi_sales_sent_single_session as S
import multi_sales_sent_mime_digest as MIME

MID="<fict@example.test>"
CRIT='HEADER Message-ID "'+MID+'"'

class FakeIMAP:
 def __init__(self,raw,uids=None):
  self.raw=raw
  self.uids=["17"] if uids is None else uids
  self.max_read_bytes=None
  self.entered=0
  self.exited=0
  self.calls=[]
 def __enter__(self):
  self.entered+=1
  return self
 def __exit__(self,*exc):
  self.exited+=1
 def search(self,folder,criterion):
  self.calls.append("search")
  assert folder=="Sent" and criterion==CRIT
  return self.uids
 def read(self,folder,uid):
  self.calls.append("read")
  assert folder=="Sent" and uid=="17"
  if len(self.raw)>self.max_read_bytes:raise ValueError("too large")
  return self.raw

def mail(message_id=MID,from_address="iris@example.test",text="hello"):
 m=EmailMessage()
 m["From"]=from_address
 m["To"]="buyer@example.test"
 m["Subject"]="Supply"
 m["Message-ID"]=message_id
 m.set_content(text)
 return m.as_bytes(policy=policy.SMTP)

class SingleSessionSafety(unittest.TestCase):
 def test_one_session_search_read(self):
  imap=FakeIMAP(mail())
  result=S.collect(SimpleNamespace(imap_scan_session=lambda:imap),CRIT)
  self.assertEqual(imap.entered,1)
  self.assertEqual(imap.exited,1)
  self.assertEqual(imap.calls,["search","read"])
  self.assertEqual(result["items"][0]["message_id"],MID)
  self.assertEqual(result["items"][0]["mime_evidence"],MIME.evidence(mail()))
 def test_duplicate_match_no_read(self):
  imap=FakeIMAP(mail(),["17","18"])
  with self.assertRaises(ValueError):S.collect(SimpleNamespace(imap_scan_session=lambda:imap),CRIT)
  self.assertEqual(imap.calls,["search"])
 def test_missing_match_no_read(self):
  imap=FakeIMAP(mail(),[])
  with self.assertRaises(ValueError):S.collect(SimpleNamespace(imap_scan_session=lambda:imap),CRIT)
  self.assertEqual(imap.calls,["search"])
 def test_uid_reuse_different_message_rejected(self):
  imap=FakeIMAP(mail(message_id="<other@example.test>"))
  with self.assertRaises(ValueError):S.collect(SimpleNamespace(imap_scan_session=lambda:imap),CRIT)
 def test_empty_mime_rejected(self):
  imap=FakeIMAP(b"")
  with self.assertRaises(ValueError):S.collect(SimpleNamespace(imap_scan_session=lambda:imap),CRIT)
 def test_oversize_rejected(self):
  imap=FakeIMAP(b"x"*(MIME.MAX_MIME_BYTES+1))
  with self.assertRaises(ValueError):S.collect(SimpleNamespace(imap_scan_session=lambda:imap),CRIT)
 def test_invalid_query_rejected_before_session(self):
  def fail():raise AssertionError("opened session")
  with self.assertRaises(ValueError):S.collect(SimpleNamespace(imap_scan_session=fail),'ALL')
