"""Synthetic CRM vault -> IMAP read-only through real signed OS child IPC."""
from test_multi_sales_m660_process_workers import PerAccountProcessTests
class ServerVaultChildE2E(PerAccountProcessTests):
 def test_two_children_server_vault_mock(self):
  a=self.supervisor.start(*self.accounts[0][:2])
  b=self.supervisor.start(*self.accounts[1][:2])
  self.assertNotEqual(a['pid'],b['pid'])
  results=[self._req(i,action='readonly_vault_imap_mock') for i in (0,1)]
  self.assertNotEqual(results[0]['slot'],results[1]['slot'])
  for result in results:
   self.assertTrue(result['ok'])
   self.assertTrue(result['readonly'])
   self.assertEqual(result['message_count'],2)
   self.assertEqual(result['credential_source'],'crm_vault_mock')
   self.assertFalse(result['send_enabled'])
   self.assertFalse(result['real_network_used'])
   self.assertNotIn('fake-server-vault-secret',str(result))
  with self.assertRaises(Exception):
   self.supervisor.request(self.accounts[0][0],self.accounts[1][1],{'action':'readonly_vault_imap_mock'})
  with self.assertRaises(Exception):
   self._req(0,action='smtp_send')
