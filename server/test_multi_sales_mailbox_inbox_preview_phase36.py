import unittest
from types import SimpleNamespace
import multi_sales_mailbox_inbox_preview as P

class FakeIMAP:
 def __init__(self):self.ops=[]
 def login(self,u,p):self.ops.append('login');return ('OK',[])
 def select(self,folder,readonly=False):
  self.ops.append(('select',folder,readonly));return ('OK',[])
 def status(self,folder,what):
  self.ops.append(('status',folder,what))
  return ('OK',[b'INBOX (UIDVALIDITY 42 UIDNEXT 4)'])
 def uid(self,cmd,*args):
  self.ops.append((cmd,args))
  if cmd=='SEARCH':return ('OK',[b'1 2 3'])
  if cmd=='FETCH':return ('OK',[(b'HEADER',b'From: Buyer <buyer@example.org>\r\nSubject: Inquiry\r\n\r\n')])
  raise AssertionError('unexpected command')
 def logout(self):self.ops.append('logout')
 def store(self,*a):raise AssertionError('STORE forbidden')
 def expunge(self):raise AssertionError('EXPUNGE forbidden')

class InboxPreviewTests(unittest.TestCase):
 def test_bounded_read_only_inbox_to_timeline(self):
  fake=FakeIMAP()
  spec=SimpleNamespace(owner_user_id='alex',account_id='mail-alex',sender='alex@example.test')
  result=P.preview(spec,'fake-secret',factory=lambda *a,**kw:fake,limit=2)
  self.assertEqual([x['uid'] for x in result['items']],[2,3])
  self.assertEqual(result['items'][0]['from'],['buyer@example.org'])
  self.assertFalse(result['persisted'])
  self.assertIn(('select','INBOX',True),fake.ops)
  self.assertEqual(fake.ops[-1],'logout')
  self.assertFalse(any(x[0] in ('STORE','EXPUNGE') for x in fake.ops if isinstance(x,tuple)))
 def test_invalid_limit_fails_before_network(self):
  with self.assertRaises(P.InboxPreviewDenied):
   P.preview(SimpleNamespace(sender='a'), 'fake',factory=lambda *a,**kw:1,limit=26)
 def test_cursor_returns_oldest_unseen_and_generation(self):
  fake=FakeIMAP()
  spec=SimpleNamespace(owner_user_id='usr_alex',account_id='mail_alex',
                       sender='alex@example.test')
  output=P.preview(spec,'fake-secret',factory=lambda *a,**kw:fake,
                   limit=1,after_uid=1,expected_uidvalidity='42')
  self.assertEqual([x['uid'] for x in output['items']],[2])
  self.assertEqual(output['next_uid'],2)
  self.assertEqual(output['uidvalidity'],'42')
  self.assertTrue(output['more_available'])
  self.assertIn(('SEARCH',(None,'UID 2:*')),fake.ops)
 def test_generation_reset_fails_before_fetch(self):
  fake=FakeIMAP()
  spec=SimpleNamespace(owner_user_id='usr_alex',account_id='mail_alex',
                       sender='alex@example.test')
  with self.assertRaises(P.InboxPreviewDenied):
   P.preview(spec,'fake',factory=lambda *a,**kw:fake,
             after_uid=2,expected_uidvalidity='43')
  self.assertFalse(any(x[0]=='FETCH' for x in fake.ops if isinstance(x,tuple)))
 def test_search_response_limit_fails_closed(self):
  fake=FakeIMAP()
  original=fake.uid
  def huge(cmd,*args):
   return ('OK',[b'1 '*40000]) if cmd=='SEARCH' else original(cmd,*args)
  fake.uid=huge
  with self.assertRaises(P.InboxPreviewDenied):
   P.preview(SimpleNamespace(owner_user_id='usr_alex',
             account_id='mail_alex',sender='alex@example.test'),
             'fake',factory=lambda *a,**kw:fake)
