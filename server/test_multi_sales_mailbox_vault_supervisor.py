import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from multi_sales_mailbox_vault_supervisor import VaultMailboxSupervisor,SupervisorDenied

class SupervisorTests(unittest.TestCase):
 def test_three_accounts_isolation_revocation_rotation(self):
  with tempfile.TemporaryDirectory() as td:
   names=('alex','iris','new_employee')
   states={name:{'active':True,'password':name+'-old'} for name in names}
   seen=[]
   def resolve(db,root,actor,account):
    who=actor.removeprefix('usr_')
    if who not in states or not states[who]['active'] or account!='mail_'+who:
     raise SupervisorDenied('not owner')
    return SimpleNamespace(account_id=account,owner_user_id=actor,
     sender=who+'@lanjingchemical.com',slot=who,queue_path=Path(td)/(who+'.db'))
   def load(db,root,actor,account,spec,*,enabled):
    self.assertTrue(enabled)
    return states[spec.slot]['password']
   def worker(ctx,secret,*,root):
    seen.append((ctx.account_id,secret))
    return {'account_id':ctx.account_id,'owner_user_id':ctx.owner_user_id,
     'sender':ctx.sender,'queue':str(ctx.queue_path.resolve())}
   sup=VaultMailboxSupervisor(Path(td)/'test.db',Path(td),Path(td),
    resolver=resolve,loader=load,worker=worker)
   for who in names:
    result=sup.bootstrap('usr_'+who,'mail_'+who,enabled=True)
    self.assertTrue(result['worker_verified'])
    self.assertEqual(result['credential_storage'],'crm_encrypted_vault')
    with self.assertRaises(SupervisorDenied):
     sup.last_identity('usr_iris' if who!='iris' else 'usr_alex','mail_'+who)
   self.assertEqual(len(set(x[1] for x in seen)),3)
   with self.assertRaises(SupervisorDenied):
    sup.bootstrap('usr_iris','mail_alex',enabled=True)
   states['alex']['active']=False
   with self.assertRaises(SupervisorDenied):
    sup.bootstrap('usr_alex','mail_alex',enabled=True)
   with self.assertRaises(SupervisorDenied):
    sup.last_identity('usr_alex','mail_alex')
   states['alex']['active']=True
   states['alex']['password']='alex-rotated'
   sup.bootstrap('usr_alex','mail_alex',enabled=True)
   self.assertEqual(seen[-1],('mail_alex','alex-rotated'))
   with self.assertRaises(SupervisorDenied):
    sup.bootstrap('usr_new_employee','mail_new_employee',enabled=False)

if __name__=='__main__':unittest.main()
