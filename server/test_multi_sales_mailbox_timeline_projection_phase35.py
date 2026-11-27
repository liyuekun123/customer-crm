import unittest
import multi_sales_mailbox_timeline_projection as P

class TimelineProjectionTests(unittest.TestCase):
 def test_header_only_projection_and_reply_thread(self):
  raw=(b'From: Buyer <buyer@example.org>\r\nTo: Alex <alex@example.test>\r\n'
       b'Subject: =?utf-8?b?5oql5Lu3?=\r\nDate: Sat, 07 Nov 2026 09:00:00 +0000\r\n'
       b'Message-ID: <a@example.org>\r\nIn-Reply-To: <old@example.org>\r\n'
       b'References: <old@example.org>\r\n\r\n')
  result=P.project_headers(raw,owner='alex',account='mail_alex',sender='alex@example.test',uid=22)
  self.assertEqual(result['subject'],'报价')
  self.assertEqual(result['from'],['buyer@example.org'])
  self.assertEqual(result['in_reply_to'],'<old@example.org>')
  self.assertFalse(result['body_loaded'])
  self.assertFalse(result['send_enabled'])
 def test_owner_and_uid_scoped_dedupe(self):
  raw=b'Subject: Hello\r\n\r\n'
  a=P.project_headers(raw,owner='alex',account='a',sender='alex@example.test',uid=1)
  b=P.project_headers(raw,owner='iris',account='a',sender='alex@example.test',uid=1)
  c=P.project_headers(raw,owner='alex',account='a',sender='alex@example.test',uid=2)
  self.assertNotEqual(a['dedupe_key'],b['dedupe_key'])
  self.assertNotEqual(a['dedupe_key'],c['dedupe_key'])
 def test_invalid_headers_and_uid_rejected(self):
  for raw,uid in ((b'',1),(b'x'*20000,1),(b'Subject: x\r\n',0),(b'Subject: x\r\n',True)):
   with self.assertRaises(P.TimelineProjectionDenied):
    P.project_headers(raw,owner='alex',account='a',sender='alex@example.test',uid=uid)
