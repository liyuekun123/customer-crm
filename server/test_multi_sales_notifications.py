"""M6-10 fake two-employee notifications and inbound-mailbox ownership tests."""
from __future__ import annotations

import os
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import multi_sales_notifications as MN
import multi_sales_api_scope as SCOPE
import router_email as EMAIL
from test_multi_sales_api_scope import SalesScopeTests


class MultiSalesNotificationTests(SalesScopeTests):
    def add_notification(self,id,cid=None,outbox=None):
        self.c.execute(
            """INSERT INTO crm_notifications(
              id,kind,severity,title,dedupe_key,customer_id,outbox_id)
              VALUES(?,'email_bounce','warning','Fake bounced mail',?,?,?)""",
            (id,id,cid,outbox),
        )
        self.c.commit()

    def test_two_sales_have_independent_receipts_and_counts(self):
        self.add_notification("N-B","C-b")
        self.add_notification("N-C","C-c")
        self.add_notification("N-SYSTEM")
        for user,expected in (("usr_b",{"N-B"}),("usr_c",{"N-C"}),
                              ("usr_alex",{"N-SYSTEM"})):
            role="admin" if user=="usr_alex" else "sales"
            result=MN.list_mine(self.c,user_id=user,role=role)
            self.assertEqual({x["id"] for x in result["items"]},expected)
            self.assertEqual(result["counts"]["unread"],1)
        MN.mark_read(self.c,user_id="usr_b",role="sales",notification_id="N-B")
        self.c.commit()
        self.assertEqual(MN.list_mine(self.c,user_id="usr_b",role="sales")["counts"]["unread"],0)
        self.assertEqual(MN.list_mine(self.c,user_id="usr_c",role="sales")["counts"]["unread"],1)
        self.assertEqual(self.c.execute(
            "SELECT is_read FROM crm_notifications WHERE id='N-B'").fetchone()[0],0)
        with self.assertRaises(MN.PersonalNotificationError):
            MN.mark_read(self.c,user_id="usr_b",role="sales",notification_id="N-C")

    def test_read_all_only_own_and_new_occurrence_reopens(self):
        self.add_notification("N-B","C-b")
        self.add_notification("N-C","C-c")
        self.assertEqual(MN.mark_all_read(self.c,user_id="usr_b",role="sales"),1)
        self.c.commit()
        self.assertEqual(MN.mark_all_read(self.c,user_id="usr_b",role="sales"),0)
        self.assertEqual(MN.list_mine(self.c,user_id="usr_c",role="sales")["counts"]["unread"],1)
        self.c.execute("UPDATE crm_notifications SET occurrence_count=occurrence_count+1 "
                       "WHERE id='N-B'")
        self.c.commit()
        new=MN.list_mine(self.c,user_id="usr_b",role="sales",unread_only=True)
        self.assertEqual(new["counts"]["unread"],1)
        self.assertEqual(new["items"][0]["id"],"N-B")
        self.assertEqual(new["items"][0]["is_read"],0)

    def test_outbox_linked_notification_uses_original_employee_sender(self):
        self.add_notification("N-EMAIL",outbox="EMAIL-b")
        self.assertEqual(MN.list_mine(self.c,user_id="usr_b",role="sales")["counts"]["total"],1)
        self.c.execute("UPDATE email_outbox SET sales_owner_user_id='usr_c' "
                       "WHERE id='EMAIL-b'")
        self.c.commit()
        self.assertEqual(MN.list_mine(self.c,user_id="usr_b",role="sales")["counts"]["total"],0)
        self.assertEqual(MN.list_mine(self.c,user_id="usr_c",role="sales")["counts"]["total"],0)

    def test_notification_endpoints_are_independent_in_multiuser(self):
        self.add_notification("N-B","C-b")
        self.add_notification("N-C","C-c")
        def open_c():
            c=sqlite3.connect(self.dbpath)
            c.row_factory=sqlite3.Row
            return c
        request=SimpleNamespace(state=SimpleNamespace(crm_user_id="usr_b",
                                                       crm_user_role="sales"))
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}),patch.object(
                EMAIL,"get_conn",side_effect=open_c):
            self.assertEqual(EMAIL.notifications(request=request)["counts"]["total"],1)
            with self.assertRaises(HTTPException) as err:
                EMAIL.read_notification("N-C",request=request)
            self.assertEqual(err.exception.status_code,403)
            self.assertEqual(EMAIL.read_all_notifications(request=request)["changed"],1)
            self.assertEqual(EMAIL.notifications(request=request)["counts"]["unread"],0)
            self.assertEqual(EMAIL.notifications(request=request,unread_only=True)["items"],[])
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM crm_notification_user_receipts WHERE user_id='usr_b'"
        ).fetchone()[0],1)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM crm_notification_user_receipts WHERE user_id='usr_c'"
        ).fetchone()[0],0)

    def test_inbound_requires_original_mailbox_not_only_customer(self):
        self.c.execute(
            """INSERT INTO email_inbound(
               id,imap_folder,imap_uid,kind,match_status,customer_id,
               mailbox_account_id)
               VALUES('IN-B','INBOX','fake-b','reply','applied','C-b','mail_c')"""
        )
        self.c.commit()
        with self.assertRaises(SCOPE.ScopeViolation):
            self.check("inbound_id","/api/email-inbound/{inbound_id}/analyze",
                       "IN-B",method="POST")
        self.c.execute("UPDATE email_inbound SET mailbox_account_id='mail_b' "
                       "WHERE id='IN-B'")
        self.c.execute(
            """INSERT INTO user_channel_bindings(
               user_id,account_id,permission,is_default,active)
               VALUES('usr_b','mail_b','owner',1,1)""",
        )
        self.c.commit()
        self.assertEqual(self.check("inbound_id","/api/email-inbound/{inbound_id}/analyze",
                                    "IN-B",method="POST"),"resource_owner")
        self.c.execute("UPDATE user_channel_bindings SET active=0 WHERE user_id='usr_b'")
        with self.assertRaises(SCOPE.ScopeViolation):
            self.check("inbound_id","/api/email-inbound/{inbound_id}/analyze",
                       "IN-B",method="POST")

    def test_customer_handoff_uses_new_owner_receipt_not_predecessor(self):
        self.add_notification("N-B","C-b")
        MN.mark_read(self.c,user_id="usr_b",role="sales",notification_id="N-B")
        self.c.execute("UPDATE customers SET owner_user_id='usr_c' WHERE id='C-b'")
        self.c.commit()
        self.assertEqual(MN.list_mine(self.c,user_id="usr_b",role="sales")["counts"]["total"],0)
        switched=MN.list_mine(self.c,user_id="usr_c",role="sales")
        self.assertEqual(switched["counts"]["total"],1)
        self.assertEqual(switched["counts"]["unread"],1)

    def test_inbound_and_linked_outbox_must_share_original_mailbox(self):
        self.c.execute(
            """INSERT INTO user_channel_bindings(
              user_id,account_id,permission,is_default,active)
              VALUES('usr_b','mail_b','owner',1,1)"""
        )
        self.c.execute(
            """INSERT INTO email_inbound(
               id,imap_folder,imap_uid,kind,match_status,customer_id,
               mailbox_account_id,outbox_id)
               VALUES('IN-LINK','INBOX','linked-b','reply','applied',
                      'C-b','mail_b','EMAIL-b')"""
        )
        self.c.commit()
        self.assertEqual(self.check("inbound_id",
            "/api/email-inbound/{inbound_id}/reanalyze","IN-LINK",method="POST"),"resource_owner")
        self.c.execute("UPDATE email_outbox SET mailbox_account_id='mail_c' "
                       "WHERE id='EMAIL-b'")
        self.c.commit()
        with self.assertRaises(SCOPE.ScopeViolation):
            self.check("inbound_id","/api/email-inbound/{inbound_id}/reanalyze",
                       "IN-LINK",method="POST")

    def test_legacy_global_get_settings_blocked_in_multiuser(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            with self.assertRaises(HTTPException) as denied:
                EMAIL.get_email_signature_settings()
            self.assertEqual(denied.exception.status_code,423)

    def test_notification_api_mutations_are_handler_verified_only(self):
        self.assertEqual(SCOPE.authorize(self.c,actor_id="usr_b",role="sales",
              template="/api/notifications/{notification_id}/read",
              params={"notification_id":"N-B"},method="POST"),"personally_bound_operation")
        self.assertEqual(SCOPE.authorize(self.c,actor_id="usr_b",role="sales",
              template="/api/notifications/read-all",params={},method="POST"),
              "personally_bound_operation")


if __name__=="__main__":
    unittest.main()
