"""4193 real Starlette route authorization, synthetic owner fixtures only."""
import os
import unittest
from unittest.mock import patch
from starlette.testclient import TestClient
import iris_email_bridge as BRIDGE
import multi_sales_vault_bootstrap_http_auth as AUTH

KEY=b'k'*32
class VaultBootstrap4193HTTPTests(unittest.TestCase):
 def test_three_owners_and_cross_account_rejected_on_real_route(self):
  client=TestClient(BRIDGE.app)
  with patch.object(BRIDGE.HUB,'inspect_readonly',side_effect=lambda db,actor,aid:
      {'ok':True} if aid=='mail_'+actor.removeprefix('usr_') else
      (_ for _ in ()).throw(BRIDGE.HUB.MailHubRegistryError('owner'))),\
      patch.object(BRIDGE.VAULT_SUPERVISOR.VaultMailboxSupervisor,'bootstrap',
       side_effect=lambda actor,aid,enabled:{'ok':True,'account_id':aid,
            'owner_user_id':actor,'worker_verified':True}),\
      patch.object(AUTH.HUB,'_key',return_value=KEY),\
      patch.dict(os.environ,{'LANJING_4193_VAULT_WORKER_BOOTSTRAP_ENABLED':'1'}):
   for actor,account in [('usr_alex','mail_alex'),('usr_iris','mail_iris'),
                         ('usr_new','mail_new')]:
    url=AUTH.target(account)
    headers=AUTH.signed_headers(account,actor,key=KEY)
    ok=client.get(url,headers=headers)
    self.assertEqual(ok.status_code,200,ok.text)
    self.assertEqual(ok.json()['owner_user_id'],actor)
    for other in ('mail_alex','mail_iris','mail_new'):
     if other==account:continue
     denied=client.get(AUTH.target(other),headers=headers)
     self.assertEqual(denied.status_code,401,denied.text)
   denied=client.get(AUTH.target('mail_alex'))
   self.assertEqual(denied.status_code,401)

if __name__=='__main__':unittest.main()
