import tempfile
import unittest
from pathlib import Path
from multi_sales_mailbox_engine_registry import MailboxContext,EngineRegistry,MailboxEngineError

class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(tempfile.mkdtemp())
        self.calls=[]
        def factory(ctx):
            engine={'sender':ctx.sender,'queue':ctx.queue_path,'scheduler':object(),'imap':object(),'smtp':object()}
            self.calls.append(ctx.account_id)
            return engine
        self.registry=EngineRegistry(factory)
    def context(self,id,owner,sender,queue=None,credential=None):
        return MailboxContext(id,owner,sender,self.root/(queue or id+'.db'),credential or 'keychain:'+id)
    def test_two_accounts_have_independent_transport_and_scheduler(self):
        alex=self.context('acc_alex','usr_alex','alex@lanjingchemical.com')
        iris=self.context('acc_iris','usr_iris','iris@lanjingchemical.com')
        a=self.registry.get(alex);i=self.registry.get(iris)
        self.assertIsNot(a,i)
        for part in ('scheduler','imap','smtp'):
            self.assertIsNot(a[part],i[part])
        self.assertNotEqual(a['queue'],i['queue'])
        self.assertIs(a,self.registry.get(alex))
        self.assertEqual(self.calls,['acc_alex','acc_iris'])
    def test_cross_owner_rejected(self):
        self.registry.get(self.context('acc_alex','usr_alex','alex@lanjingchemical.com'))
        with self.assertRaises(MailboxEngineError):self.registry.for_owner('acc_alex','usr_iris')
    def test_queue_reuse_rejected(self):
        self.registry.get(self.context('acc_alex','usr_alex','alex@lanjingchemical.com',queue='shared.db'))
        with self.assertRaises(MailboxEngineError):self.registry.get(self.context('acc_iris','usr_iris','iris@lanjingchemical.com',queue='shared.db'))
    def test_credential_reuse_rejected(self):
        self.registry.get(self.context('acc_alex','usr_alex','alex@lanjingchemical.com',credential='keychain:shared'))
        with self.assertRaises(MailboxEngineError):self.registry.get(self.context('acc_iris','usr_iris','iris@lanjingchemical.com',credential='keychain:shared'))
    def test_account_rebind_rejected(self):
        self.registry.get(self.context('acc_alex','usr_alex','alex@lanjingchemical.com'))
        with self.assertRaises(MailboxEngineError):self.registry.get(self.context('acc_alex','usr_iris','alex@lanjingchemical.com'))
    def test_failed_factory_not_registered(self):
        reg=EngineRegistry(lambda ctx: (_ for _ in ()).throw(RuntimeError('offline')))
        with self.assertRaises(RuntimeError):reg.get(self.context('acc_new','usr_new','new@lanjingchemical.com'))
        with self.assertRaises(MailboxEngineError):reg.for_owner('acc_new','usr_new')

if __name__=='__main__':unittest.main()
