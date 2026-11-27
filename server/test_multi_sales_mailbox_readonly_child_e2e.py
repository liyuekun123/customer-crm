"""Two real OS subprocesses; fictional accounts; no Keychain or network."""
from test_multi_sales_m660_process_workers import PerAccountProcessTests

class ReadonlyChildE2E(PerAccountProcessTests):
    def test_two_children_mock_credential_and_readonly_imap(self):
        first=self.supervisor.start(*self.accounts[0][:2])
        second=self.supervisor.start(*self.accounts[1][:2])
        self.assertNotEqual(first['pid'],second['pid'])
        a=self._req(0,action='readonly_probe_mock')
        b=self._req(1,action='readonly_probe_mock')
        self.assertTrue(a['credential_checked_in_child'])
        self.assertTrue(b['credential_checked_in_child'])
        self.assertNotEqual(a['slot'],b['slot'])
        self.assertNotEqual(a['sender'],b['sender'])
        self.assertNotEqual(a['pid'],b['pid'])
        for result in (a,b):
            self.assertFalse(result['real_network_used'])
            self.assertFalse(result['send_enabled'])
            self.assertEqual(result['imap_mode'],'mock_only')
        with self.assertRaises(Exception):
            self.supervisor.request(self.accounts[0][0],self.accounts[1][1],{'action':'readonly_probe_mock'})
        with self.assertRaises(Exception):
            self._req(0,action='smtp_send')
