import socket,unittest
from unittest.mock import patch
from multi_sales_mailbox_imap_readonly import _public_endpoint,ReadonlyIMAPDenied,_PinnedTLSIMAP

class DNSPinTests(unittest.TestCase):
 def test_public_ip_is_pinned(self):
  answer=lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,'',('8.8.8.8',993))]
  self.assertEqual(_public_endpoint('imap.hostinger.com',993,resolver=answer)[3],('8.8.8.8',993))
 def test_any_private_result_rejects_entire_answer(self):
  for ip in ('127.0.0.1','10.0.0.3','192.168.1.1','169.254.1.1','::1','fd00::1'):
   family=socket.AF_INET6 if ':' in ip else socket.AF_INET
   answer=lambda *a,**k:[(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,'',('8.8.8.8',993)),(family,socket.SOCK_STREAM,socket.IPPROTO_TCP,'',(ip,993))]
   with self.assertRaises(ReadonlyIMAPDenied):_public_endpoint('imap.hostinger.com',993,resolver=answer)
 def test_tls_uses_original_hostname_and_pinned_ip(self):
  calls=[]
  class Sock:
   def settimeout(self,t):pass
   def connect(self,addr):calls.append(('connect',addr))
   def close(self):pass
  class TLS:
   def wrap_socket(self,sock,server_hostname):calls.append(('tls',server_hostname));return 'TLS'
  imap=object.__new__(_PinnedTLSIMAP)
  imap.host='imap.hostinger.com';imap.port=993;imap.ssl_context=TLS()
  with patch('multi_sales_mailbox_imap_readonly._public_endpoint',return_value=(socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,('8.8.8.8',993))),patch('multi_sales_mailbox_imap_readonly.socket.socket',return_value=Sock()):
   self.assertEqual(imap._create_socket(5),'TLS')
  self.assertEqual(calls,[('connect',('8.8.8.8',993)),('tls','imap.hostinger.com')])
if __name__=='__main__':unittest.main()
