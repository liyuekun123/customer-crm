import time,unittest
import multi_sales_mailbox_synthetic_http_auth as AUTH
import multi_sales_mail_hub_m658 as HUB
KEY=b'synthetic-http-hmac-key-32-bytes-12345'
class SyntheticAuthTests(unittest.TestCase):
 def test_valid_signature(self):
  path=AUTH.target('mail_iris');headers=AUTH.signed_headers('mail_iris','usr_iris',key=KEY)
  self.assertEqual(AUTH.verify_headers('GET',path,headers,key=KEY),('usr_iris','mail_iris'))
 def test_wrong_account(self):
  headers=AUTH.signed_headers('mail_iris','usr_iris',key=KEY)
  with self.assertRaises(HUB.MailHubAuthError):
   AUTH.verify_headers('GET',AUTH.target('mail_alex_lanjing'),headers,key=KEY)
 def test_expired(self):
  headers=AUTH.signed_headers('mail_iris','usr_iris',timestamp=int(time.time())-100,key=KEY)
  with self.assertRaises(HUB.MailHubAuthError):
   AUTH.verify_headers('GET',AUTH.target('mail_iris'),headers,key=KEY)
 def test_wrong_route(self):
  headers=AUTH.signed_headers('mail_iris','usr_iris',key=KEY)
  with self.assertRaises(HUB.MailHubAuthError):
   AUTH.verify_headers('GET',HUB.target('mail_iris'),headers,key=KEY)
