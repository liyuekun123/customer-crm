import unittest
from pathlib import Path
from unittest.mock import patch
from multi_sales_mailbox_worker_gateway import SyntheticWorkerGateway
from multi_sales_mailbox_engine_registry import MailboxEngineError

class GatewayTests(unittest.TestCase):
    @patch('multi_sales_mailbox_worker_gateway.SyntheticMailboxSupervisor')
    def test_account_routing_uses_bound_identity(self, supervisor):
        gateway=SyntheticWorkerGateway(Path('/tmp/mock-crm.db'),Path('/tmp/mock-runtime'))
        def account(db,actor,id):
            if (actor,id) not in (('usr_alex','acc_alex'),('usr_iris','acc_iris')):
                raise MailboxEngineError('unauthorized')
            return {'mailbox_id':id+'@example.test'}
        def spec(data,root):
            from types import SimpleNamespace
            id=data['mailbox_id'].split('@')[0]
            return SimpleNamespace(account_id=id,owner_user_id='usr_'+id.split('_')[1],sender=data['mailbox_id'],queue_path=Path('/tmp/'+id+'.db'),keychain_service='mock:'+id,keychain_account=data['mailbox_id'])
        with patch('multi_sales_mailbox_worker_gateway.HUB.inspect_readonly',side_effect=account),patch('multi_sales_mailbox_worker_gateway.RUNTIME.spec_for',side_effect=spec):
            gateway.start('usr_alex','acc_alex')
            gateway.start('usr_iris','acc_iris')
            gateway.request('usr_alex','acc_alex',{'action':'ping'})
            gateway.request('usr_iris','acc_iris',{'action':'ping'})
            with self.assertRaises(MailboxEngineError):gateway.request('usr_alex','acc_iris',{'action':'ping'})
        self.assertEqual(supervisor.return_value.request.call_count,2)
        gateway.close()
        supervisor.return_value.close_all.assert_called_once()
    @patch('multi_sales_mailbox_worker_gateway.SyntheticMailboxSupervisor')
    def test_real_sender_never_started(self, supervisor):
        gateway=SyntheticWorkerGateway(Path('/tmp/mock-crm.db'),Path('/tmp/mock-runtime'))
        with patch('multi_sales_mailbox_worker_gateway.HUB.inspect_readonly',return_value={'mailbox_id':'alex@lanjingchemical.com'}):
            with self.assertRaises(MailboxEngineError):gateway.start('usr_alex','acc_alex')
        supervisor.return_value.start.assert_not_called()

if __name__=='__main__':unittest.main()
