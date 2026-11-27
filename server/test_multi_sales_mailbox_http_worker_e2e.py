"""Actual Starlette HTTP -> signed owner -> real OS child -> mock vault/IMAP."""
import os,unittest
from unittest.mock import patch
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
import iris_email_bridge as BRIDGE
import multi_sales_mailbox_synthetic_http_auth as AUTH
import multi_sales_mail_hub_m658 as HUB
from test_multi_sales_m660_process_workers import PerAccountProcessTests

KEY=b'http-worker-e2e-synthetic-secret-key-12345'
class HTTPWorkerE2E(PerAccountProcessTests):
 def setUp(self):
  super().setUp()
  self.app=Starlette(routes=[Route('/_internal/mailboxes/{account_id}/vault-imap-synthetic',BRIDGE.account_hub_vault_imap_synthetic,methods=['GET'])])
  self.app.state.synthetic_vault_imap_supervisor=self.supervisor
  self.client=TestClient(self.app)
  self.addCleanup(self.client.close)
  self.dbpatch=patch.object(BRIDGE,'CRM_DB',self.db)
  self.dbpatch.start();self.addCleanup(self.dbpatch.stop)
  self.keypatch=patch.object(HUB.RECEIPT,'keychain_key',return_value=KEY)
  self.keypatch.start();self.addCleanup(self.keypatch.stop)
 def call(self,actor,account,headers=None):
  return self.client.get(AUTH.target(account),headers=headers or AUTH.signed_headers(account,actor,key=KEY))
 def test_http_two_real_os_children_and_mock_vault(self):
  self.supervisor.start(*self.accounts[0][:2]);self.supervisor.start(*self.accounts[1][:2])
  responses=[self.call(uid,aid) for uid,aid,_ in self.accounts[:2]]
  for response in responses:
   self.assertEqual(response.status_code,200,response.text)
   result=response.json()
   self.assertEqual(result['credential_source'],'crm_vault_mock')
   self.assertTrue(result['readonly'])
   self.assertFalse(result['send_enabled'])
   self.assertFalse(result['real_network_used'])
   self.assertNotIn('fake-server-vault-secret',response.text)
  self.assertNotEqual(responses[0].json()['pid'],responses[1].json()['pid'])
 def test_cross_owner_rejected(self):
  self.supervisor.start(*self.accounts[1][:2])
  self.assertEqual(self.call('usr_alex','mail_iris').status_code,401)
 def test_wrong_path_signature_rejected(self):
  self.supervisor.start(*self.accounts[1][:2])
  headers=AUTH.signed_headers('mail_alex_lanjing','usr_iris',key=KEY)
  self.assertEqual(self.call('usr_iris','mail_iris',headers=headers).status_code,401)
 def test_production_gate_closed(self):
  self.supervisor.start(*self.accounts[1][:2])
  with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}):
   response=self.call('usr_iris','mail_iris')
  self.assertEqual(response.status_code,423)
  self.assertEqual(response.json()['status'],'not_commissioned')
if __name__=='__main__':unittest.main()
