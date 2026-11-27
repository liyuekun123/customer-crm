"""Two real OS child processes exercise signed IPC -> read-only IMAP mock."""
from test_multi_sales_m660_process_workers import PerAccountProcessTests
class IMAPChildE2E(PerAccountProcessTests):
 def test_two_children_readonly_imap_and_account_isolation(self):
  a=self.supervisor.start(*self.accounts[0][:2])
  b=self.supervisor.start(*self.accounts[1][:2])
  self.assertNotEqual(a['pid'],b['pid'])
  results=[self._req(i,action='readonly_imap_mock') for i in (0,1)]
  self.assertNotEqual(results[0]['slot'],results[1]['slot'])
  self.assertNotEqual(results[0]['sender'],results[1]['sender'])
  for x in results:
   self.assertTrue(x['readonly'])
   self.assertEqual(x['message_count'],2)
   self.assertFalse(x['send_enabled'])
   self.assertFalse(x['real_network_used'])
  with self.assertRaises(Exception):
   self._req(0,action='smtp_send')
