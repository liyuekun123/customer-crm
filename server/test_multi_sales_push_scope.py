"""M6-11 fake employee push ownership and quote-link isolation."""
import os
import sqlite3
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from fastapi import HTTPException
import db
import notification_service as NS
import multi_sales_push_scope as SCOPE
import web_push_service as PUSH
import router_push as ROUTE
import router_write as RW
from test_multi_sales_api_scope import SalesScopeTests


class MultiSalesPushTests(SalesScopeTests):
    def setUp(self):
        super().setUp()
        self.c.execute(
            """INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active)
               VALUES('usr_b','mail_b','owner',1,1)""")
        self.c.execute(
            """INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active)
               VALUES('usr_c','mail_c','owner',1,1)""")
        self.c.commit()

    @staticmethod
    def endpoint(label):
        return "https://push.fake.test/"+label

    def subscribe(self,user,label,*,role="sales"):
        return PUSH.upsert_subscription(
            self.c,endpoint=self.endpoint(label),p256dh="fake-p256dh",
            auth="fake-auth",device_label=label,user_id=user)

    def push_alert(self,ref,*,source=None):
        key=source or "approval:email:"+ref
        self.c.execute(
            """INSERT INTO web_push_alert_state(
              source_key,category,source_ref,title,body,target_url,priority,
              active,activation_no,activated_at,source_updated_at,first_seen_at,last_seen_at)
              VALUES(?,'approval',?,'Fake approval','Sensitive fake body','/?view=approvals',
                     2,1,1,'2030-01-01 00:00:00','2030-01-01 00:00:00',
                     '2030-01-01 00:00:00','2030-01-01 00:00:00')""",
            (key,ref))

    def test_scheduler_incident_push_only_reaches_active_admin(self):
        notice = NS.upsert_notification(
            self.c, dedupe_key='scheduler-incident:synthetic',
            kind='scheduler_followup_stuck', severity='error',
            title='Synthetic P0', body='Synthetic task retries only')
        with patch.dict(os.environ, {'CRM_MULTI_USER_AUTH': '1'}):
            PUSH.reconcile_sources(self.c, queue=False)
            key = 'p1:system:' + notice['id']
            self.assertTrue(SCOPE.source_visible(self.c, 'usr_alex', key))
            self.assertFalse(SCOPE.source_visible(self.c, 'usr_b', key))
            self.assertFalse(SCOPE.source_visible(self.c, 'usr_c', key))
            NS.resolve_notification(self.c, 'scheduler-incident:synthetic')
            self.assertFalse(SCOPE.source_visible(self.c, 'usr_alex', key))

    def test_smtp_incident_push_admin_only(self):
        notice=NS.upsert_notification(self.c,dedupe_key="smtp-channel:synthetic",
            kind="smtp_channel_failure",severity="error",title="SMTP synthetic incident")
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            PUSH.reconcile_sources(self.c,queue=False)
            key="p1:system:"+notice["id"]
            self.assertTrue(SCOPE.source_visible(self.c,"usr_alex",key))
            self.assertFalse(SCOPE.source_visible(self.c,"usr_b",key))
            self.assertFalse(SCOPE.source_visible(self.c,"usr_c",key))
            NS.resolve_notification(self.c,"smtp-channel:synthetic")
            self.assertFalse(SCOPE.source_visible(self.c,"usr_alex",key))

    def test_device_owner_is_signed_user_not_endpoint_string(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            self.subscribe("usr_b","phone-b")
            self.c.commit()
            self.assertEqual(self.c.execute(
                "SELECT user_id FROM web_push_subscriptions WHERE endpoint=?",
                (self.endpoint("phone-b"),)).fetchone()[0],"usr_b")
            with self.assertRaises(ValueError):
                self.subscribe("usr_c","phone-b")
            with self.assertRaises(ValueError):
                PUSH.disable_subscription(self.c,self.endpoint("phone-b"),user_id="usr_c")
            self.assertTrue(PUSH.disable_subscription(
                self.c,self.endpoint("phone-b"),user_id="usr_b"))
            self.assertEqual(SCOPE.status_mine(self.c,user_id="usr_c",role="sales")[
                "subscriptions"]["total"],0)

    def test_legacy_unbound_subscription_not_claimed_by_employee(self):
        PUSH.upsert_subscription(self.c,endpoint=self.endpoint("legacy"),
                                 p256dh="fake",auth="fake")
        self.c.commit()
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            with self.assertRaises(ValueError):
                self.subscribe("usr_b","legacy")
            self.assertFalse(SCOPE.owner_of_subscription(
                self.c,self.endpoint("legacy"))[0])
            with self.assertRaises(ValueError):
                PUSH.upsert_subscription(self.c,endpoint=self.endpoint("new"),
                                         p256dh="fake",auth="fake")

    def test_company_push_queue_only_original_mailbox_owner(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            self.subscribe("usr_b","B")
            self.subscribe("usr_c","C")
            self.push_alert("EMAIL-b")
            self.c.commit()
            self.assertTrue(SCOPE.source_visible(self.c,"usr_b","approval:email:EMAIL-b"))
            self.assertFalse(SCOPE.source_visible(self.c,"usr_c","approval:email:EMAIL-b"))
            self.assertEqual(PUSH._queue_deliveries(self.c),1)
            jobs=[tuple(row) for row in self.c.execute(
                """SELECT s.user_id,d.source_key FROM web_push_deliveries d
                   JOIN web_push_subscriptions s ON s.id=d.subscription_id""")]
            self.assertEqual(jobs,[("usr_b","approval:email:EMAIL-b")])

    def test_owner_transfer_or_employee_suspension_disables_stale_queued_notification(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            self.subscribe("usr_b","B")
            self.push_alert("EMAIL-b")
            self.c.commit()
            self.assertEqual(PUSH._queue_deliveries(self.c),1)
            self.c.execute("UPDATE customers SET owner_user_id='usr_c' WHERE id='C-b'")
            self.c.commit()
            with patch.object(PUSH,"_keychain_private_key",return_value="mock-private"), \
                 patch.object(PUSH,"_send_one",
                     side_effect=AssertionError("Stale cross-owner push must never send")):
                result=PUSH.send_pending(self.c)
            self.assertEqual(result["sent"],0)
            self.assertEqual(self.c.execute(
                "SELECT status FROM web_push_deliveries").fetchone()[0],"dead")
            self.assertFalse(SCOPE.source_visible(self.c,"usr_b","approval:email:EMAIL-b"))

    def test_unbound_legacy_device_does_not_receive_multisales_push(self):
        PUSH.upsert_subscription(self.c,endpoint=self.endpoint("old"),p256dh="foo",auth="bar")
        self.push_alert("EMAIL-b")
        self.c.commit()
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            self.assertEqual(PUSH._queue_deliveries(self.c),0)

    def test_push_api_requires_signed_actor_and_blocks_global_test(self):
        payload=ROUTE.SubscribeIn(endpoint=self.endpoint("signed"),
            keys=ROUTE.SubscriptionKeys(p256dh="key",auth="key"))
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}):
            with self.assertRaises(HTTPException):
                ROUTE.subscribe(payload)
            with self.assertRaises(HTTPException):
                ROUTE.test_push()
            request=SimpleNamespace(state=SimpleNamespace(crm_user_id="usr_b",
                                                           crm_user_role="sales"))
            def conn():
                c=sqlite3.connect(self.dbpath)
                c.row_factory=sqlite3.Row
                return c
            with patch.object(ROUTE,"get_conn",side_effect=conn):
                result=ROUTE.subscribe(payload,request=request)
                self.assertEqual(result["subscription"]["enabled"],1)
                status=ROUTE.get_push_status(request=request)
                self.assertEqual(status["subscriptions"]["total"],1)
                self.assertIn('configured',status)
                self.assertIn('public_key',status)
                other=SimpleNamespace(state=SimpleNamespace(crm_user_id="usr_c",
                                                            crm_user_role="sales"))
                payload_check=ROUTE.BindingCheckIn(endpoint=self.endpoint('signed'))
                self.assertTrue(ROUTE.check_device_binding(
                    payload_check,request=request)['bound'])
                self.assertFalse(ROUTE.check_device_binding(
                    payload_check,request=other)['bound'])
                self.assertFalse(ROUTE.check_device_binding(
                    ROUTE.BindingCheckIn(endpoint=self.endpoint('not-this-device')),
                    request=request)['bound'])
                with self.assertRaises(HTTPException):
                    ROUTE.unsubscribe(ROUTE.UnsubscribeIn(endpoint=self.endpoint("signed")),request=other)
                self.assertTrue(ROUTE.unsubscribe(
                    ROUTE.UnsubscribeIn(endpoint=self.endpoint("signed")),request=request)["disabled"])

    def test_personal_push_test_never_delivers_to_other_employee(self):
        # The production native gateway keeps legacy M2 off while Push alone
        # receives signed identities from the trusted 4181 gateway.
        with patch.dict(os.environ,{
                'CRM_MULTI_USER_AUTH':'0','CRM_WEB_PUSH_SCOPED':'1'}):
            self.subscribe('usr_b','phone-b')
            self.subscribe('usr_c','phone-c')
            self.c.commit()
            request=SimpleNamespace(state=SimpleNamespace(
                crm_user_id='usr_b',crm_user_role='sales'))
            def conn():
                c=sqlite3.connect(self.dbpath)
                c.row_factory=sqlite3.Row
                return c
            with patch.object(ROUTE,'get_conn',side_effect=conn), \
                 patch.object(PUSH,'_keychain_private_key',return_value='fake-key'), \
                 patch.object(PUSH,'_send_one',return_value=(True,201,None)) as send, \
                 patch.object(PUSH,'status',return_value={
                     'enabled':True,'configured':True,'public_key':'fake-public',
                     'key_error':None,'interval_seconds':15}):
                status=ROUTE.get_push_status(request=request)
                self.assertEqual(status['public_key'],'fake-public')
                self.assertEqual(status['subscriptions']['enabled'],1)
                self.assertEqual(status['scope'],'mine')
                result=ROUTE.test_push(request=request)
            self.assertTrue(result['source_key'].startswith('test:user:usr_b:'))
            self.assertEqual(result['delivery']['sent'],1)
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args[0][0]['user_id'],'usr_b')
            self.assertFalse(SCOPE.source_visible(
                self.c,'usr_c',result['source_key']))
            self.assertTrue(SCOPE.source_visible(
                self.c,'usr_b',result['source_key']))

    def test_task_and_supply_push_scopes_fail_closed_for_other_employees(self):
        self.c.execute(
            """INSERT INTO tasks(id,customer_id,status,processing_state,note,assigned_user_id)
               VALUES('TASK-B','C-b','open','needs_human','Requires review','usr_b')"""
        )
        self.c.execute(
            """INSERT INTO tasks(id,customer_id,status,processing_state,note,assigned_user_id)
               VALUES('P1-B','C-b','open','needs_human','【系统高风险异常待处理】 Fake','usr_b')"""
        )
        records=[
            ("needs-human:TASK-B","needs_human","TASK-B"),
            ("p1:P1-B","p1","P1-B"),
            ("p1:supply:NOTICE-X","p1","NOTICE-X"),
            ("approval:whatsapp:WA-X","approval","WA-X"),
        ]
        for source,category,ref in records:
            self.c.execute(
                """INSERT INTO web_push_alert_state(
                     source_key,category,source_ref,title,body,target_url,priority,
                     active,activation_no,activated_at,first_seen_at,last_seen_at)
                   VALUES(?,?,?,'Safe fake','Fake details','/',1,1,1,
                          '2030-01-01 00:00:00','2030-01-01 00:00:00',
                          '2030-01-01 00:00:00')""",
                (source,category,ref),
            )
        self.c.commit()
        self.assertTrue(SCOPE.source_visible(self.c,"usr_b","needs-human:TASK-B"))
        self.assertTrue(SCOPE.source_visible(self.c,"usr_b","p1:P1-B"))
        self.assertFalse(SCOPE.source_visible(self.c,"usr_c","p1:P1-B"))
        self.assertFalse(SCOPE.source_visible(self.c,"usr_b","p1:supply:NOTICE-X"))
        self.assertTrue(SCOPE.source_visible(self.c,"usr_alex","p1:supply:NOTICE-X"))
        self.assertFalse(SCOPE.source_visible(self.c,"usr_b","approval:whatsapp:WA-X"))
        self.c.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_b'")
        self.assertFalse(SCOPE.source_visible(self.c,"usr_b","p1:P1-B"))
        self.assertFalse(SCOPE.source_visible(self.c,"usr_b","needs-human:TASK-B"))

    def test_quote_cannot_reference_foreign_customer_event(self):
        def conn():
            c=sqlite3.connect(self.dbpath)
            c.row_factory=sqlite3.Row
            return c
        with patch.object(RW,"get_conn",side_effect=conn):
            with self.assertRaises(HTTPException) as err:
                RW.create_quote("C-b",RW.QuoteIn(product_name="AO168",event_id="EV-c"))
            self.assertEqual(err.exception.status_code,409)
            with self.assertRaises(HTTPException) as err:
                RW.patch_quote("Q-b",RW.QuoteIn(event_id="EV-c"))
            self.assertEqual(err.exception.status_code,409)
            result=RW.patch_quote("Q-b",RW.QuoteIn(event_id="EV-b"))
            self.assertTrue(result["ok"])
            self.assertEqual(self.c.execute(
                "SELECT event_id FROM quotes WHERE id='Q-b'").fetchone()[0],"EV-b")


if __name__=="__main__":
    unittest.main()
