import tempfile
import unittest
from pathlib import Path
from multi_sales_mailbox_engine_registry import MailboxContext,EngineRegistry,MailboxEngineError
from multi_sales_mailbox_engine_adapter import MailboxEngine,MailboxOperations

class EngineAdapterTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp())
        self.events=[]
        def factory(ctx):
            def operation(name):
                def call(*args,**kwargs):
                    self.events.append((ctx.account_id,name,args,kwargs))
                    return {'account':ctx.account_id,'op':name}
                return call
            return MailboxEngine(ctx,MailboxOperations(**{
                name:operation(name) for name in MailboxOperations.__dataclass_fields__}))
        self.registry=EngineRegistry(factory)
        self.alex=self.registry.get(MailboxContext('acc_alex','usr_alex','alex@lanjingchemical.com',self.root/'alex.db','keychain:alex'))
        self.iris=self.registry.get(MailboxContext('acc_iris','usr_iris','iris@lanjingchemical.com',self.root/'iris.db','keychain:iris'))
    def test_smtp_is_account_bound(self):
        self.assertEqual(self.alex.smtp_send_result(expected_sender='alex@lanjingchemical.com',to='fake@example.invalid')['account'],'acc_alex')
        self.assertEqual(self.iris.smtp_send_result(expected_sender='iris@lanjingchemical.com',to='fake@example.invalid')['account'],'acc_iris')
        with self.assertRaises(MailboxEngineError):self.alex.smtp_send_result(expected_sender='iris@lanjingchemical.com',to='fake@example.invalid')
        self.assertEqual(len(self.events),2)
    def test_schedule_rejects_sender_mismatch(self):
        with self.assertRaises(MailboxEngineError):self.iris.schedule_add_result(expected_sender='alex@lanjingchemical.com',subject='fake')
        self.assertFalse(self.events)
    def test_imap_and_queue_ops_isolated(self):
        self.alex.imap_history_search_result(folder='INBOX')
        self.iris.thread_headers_result(message_id='<fake@example.invalid>')
        self.alex.schedule_get_result('job1')
        self.iris.schedule_cancel_result('job2')
        self.assertEqual([x[0] for x in self.events],['acc_alex','acc_iris','acc_alex','acc_iris'])
    def test_all_legacy_contract_operations_bound(self):
        self.assertEqual(len(MailboxOperations.__dataclass_fields__),9)
        self.assertEqual(self.iris.archive_recovery_result('fake')['account'],'acc_iris')
    def test_cross_owner_lookup_fails(self):
        with self.assertRaises(MailboxEngineError):self.registry.for_owner('acc_alex','usr_iris')

if __name__=='__main__':unittest.main()
