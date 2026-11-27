"""Ensure real CRM send routes propagate authenticated employee principal."""
import unittest
from types import SimpleNamespace
from fastapi import HTTPException
import router_email as R
class Tests(unittest.TestCase):
 def test_alex_authenticated(self):
  row={"mailbox_account_id":"a","sales_owner_user_id":"alex"}
  req=SimpleNamespace(state=SimpleNamespace(crm_user_id="alex"))
  self.assertEqual(R._bound_dispatch_actor(row,req),"alex")
 def test_iris_authenticated(self):
  row={"mailbox_account_id":"i","sales_owner_user_id":"iris"}
  req=SimpleNamespace(state=SimpleNamespace(crm_user_id="iris"))
  self.assertEqual(R._bound_dispatch_actor(row,req),"iris")
 def test_cross_account_denied(self):
  row={"mailbox_account_id":"i","sales_owner_user_id":"iris"}
  req=SimpleNamespace(state=SimpleNamespace(crm_user_id="alex"))
  with self.assertRaises(HTTPException):R._bound_dispatch_actor(row,req)
 def test_background_without_identity_denied(self):
  with self.assertRaises(HTTPException):
   R._bound_dispatch_actor({"mailbox_account_id":"i","sales_owner_user_id":"iris"},None)
 def test_legacy_unbound_keeps_existing_path(self):
  self.assertIsNone(R._bound_dispatch_actor({"mailbox_account_id":None},None))
if __name__=="__main__":unittest.main()
