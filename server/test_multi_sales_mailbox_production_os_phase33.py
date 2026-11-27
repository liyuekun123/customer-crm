"""Real OS process exercises production_serve IPC with patched fake transports."""
import json,os,select,subprocess,sys,unittest
from pathlib import Path
import multi_sales_mailbox_ipc_auth as IPC

SCRIPT=r'''
import os,sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import multi_sales_mailbox_production_readonly_child as child
spec=SimpleNamespace(owner_user_id='owner',account_id='mail',slot='slot',sender='owner@example.test')
result={'ok':True,'account_id':'mail','slot':'slot','sender':spec.sender,'authenticated':True,'mail_read':False,'readonly':True,'send_enabled':False}
with patch.object(child,'assert_crm_vault_root'),patch.object(child.HUB,'inspect_readonly',return_value={}),patch.object(child.RUNTIME,'spec_for',return_value=spec),patch.object(child,'run_auth',return_value=result):
 child.production_serve(Path('/tmp/fake-db'),Path('/tmp/fake-root'),'owner','mail')
'''

class ProductionOSProtocolTests(unittest.TestCase):
 def test_signed_production_ipc_in_real_os_process_fake_transports(self):
  env={'PATH':'/usr/bin:/bin','PYTHONUNBUFFERED':'1','PYTHONPATH':str(Path(__file__).parent),
       'CRM_TEST_MODE':'0','LANJING_4193_IMAP_AUTH_COMMISSIONED':'1',
       'LANJING_4193_PRODUCTION_READONLY_CHILD':'1'}
  proc=subprocess.Popen([sys.executable,'-c',SCRIPT],env=env,stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,bufsize=1)
  try:
   key=b'K'*32
   identity={'account_id':'mail','owner':'owner','slot':'slot'}
   proc.stdin.write(json.dumps({'ipc_bootstrap_key':key.hex()})+'\n');proc.stdin.flush()
   ready,_,_=select.select([proc.stdout],[],[],3)
   self.assertTrue(ready,'child startup timed out')
   status=IPC.verify(key,identity,json.loads(proc.stdout.readline()),set())
   self.assertEqual(status['phase'],'ready')
   request=IPC.sign(key,identity,{'action':'auth_only'})
   proc.stdin.write(json.dumps(request)+'\n');proc.stdin.flush()
   ready,_,_=select.select([proc.stdout],[],[],3)
   self.assertTrue(ready,'child response timed out')
   receipt=IPC.verify(key,identity,json.loads(proc.stdout.readline()),set())
   self.assertEqual(receipt['request_nonce'],request['nonce'])
   self.assertEqual(receipt['result']['account_id'],'mail')
   self.assertTrue(receipt['result']['real_network_used'])
   self.assertFalse(receipt['result']['mail_read'])
   self.assertFalse(receipt['result']['send_enabled'])
   self.assertEqual(proc.wait(timeout=3),0)
  finally:
   if proc.poll() is None:proc.kill()
   proc.wait(timeout=3)
   proc.stdin.close();proc.stdout.close();proc.stderr.close()
