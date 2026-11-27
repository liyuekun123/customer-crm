import unittest
from unittest.mock import patch
import multi_sales_vault_bootstrap_http_auth as AUTH
import multi_sales_mail_hub_supervisor_m726 as AUDIT

KEY=b'k'*32
class VaultBootstrapHTTPAuthTests(unittest.TestCase):
 def test_three_employee_signed_requests_and_cross_owner_rejection(self):
  accounts=[('usr_alex','mail_alex'),('usr_iris','mail_iris'),
            ('usr_new','mail_new')]
  for actor,account in accounts:
   path=AUTH.target(account)
   headers=AUTH.signed_headers(account,actor,timestamp=1790000000,key=KEY)
   self.assertEqual(AUTH.verify_headers('GET',path,headers,
       now=1790000000,key=KEY),(actor,account))
   for other,other_account in accounts:
    if other_account==account:continue
    with self.assertRaises(AUTH.BootstrapAuthDenied):
     AUTH.verify_headers('GET',AUTH.target(other_account),headers,
                         now=1790000000,key=KEY)
   with self.assertRaises(AUTH.BootstrapAuthDenied):
    AUTH.verify_headers('POST',path,headers,now=1790000000,key=KEY)
   with self.assertRaises(AUTH.BootstrapAuthDenied):
    AUTH.verify_headers('GET',path,headers,now=1790000100,key=KEY)
   # An audit-readiness signature must never authorize Vault bootstrap.
   audit=AUDIT.signed_headers(account,actor,timestamp=1790000000,key=KEY)
   with self.assertRaises(AUTH.BootstrapAuthDenied):
    AUTH.verify_headers('GET',path,audit,now=1790000000,key=KEY)

if __name__=='__main__':unittest.main()
