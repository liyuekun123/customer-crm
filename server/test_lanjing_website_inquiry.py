"""Live-channel-isolated Lanjing Pboot inquiry intake contract.

All tests use temporary SQLite and synthetic form records. No website form is
submitted, no customer is emailed, no remote database is modified.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from fastapi import HTTPException

os.environ["CRM_TEST_MODE"] = "1"
os.environ["WEBSITE_INQUIRY_SYNC_ENABLED"] = "0"

import db
import website_inquiry_sync as WIS
import router_website as WEB_ROUTER


class LanjingWebsiteInquiryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="lanjing-inquiry-test-")
        self.addCleanup(self.temp.cleanup)
        self.context = patch.object(db, "DB_PATH", str(Path(self.temp.name)/"lanjing_test.db"))
        self.context.start()
        self.addCleanup(self.context.stop)
        changes=[
            ("_ACTIVE_COMPANY","LANJING"),
            ("_IS_LANJING",True),
            ("_SITE_DOMAIN","lanjingchemical.com"),
            ("_SITE_MAILBOX","info@lanjingchemical.com"),
            ("_SCOPE","website_inquiry:lanjingchemical.com"),
            ("_SNAPSHOT_UIDVALIDITY","lanjingchemical-v1"),
            ("_REMOTE_CONFIG_FILE","config/database.php"),
        ]
        for name,value in changes:
            c=patch.object(WIS,name,value)
            c.start()
            self.addCleanup(c.stop)
        connection=db.get_conn()
        db.init_db(connection)
        connection.commit()
        connection.close()

    @staticmethod
    def form(rid,**extra):
        data={
            "id":rid,"acode":"en",
            "company":"Example Lanjing Polymer",
            "contacts":"Purchasing Director",
            "email":"buyer@sample-polymer.example",
            "mobile":"+86 15500000000",
            "content":"Please quote AO-1010, 1 MT, FOB Qingdao",
            "create_time":"2026-10-20 17:00:00",
        }
        data.update(extra)
        return data

    def test_first_form_imported_and_original_crm_tasks_created(self):
        requests=[]
        def fetch(after,*,limit):
            requests.append((after,limit))
            return {"ok":True,"schema_ready":True,"max_id":1,
                    "records":[self.form(1)]}
        first=WIS.sync_once(fetcher=fetch)
        self.assertTrue(first["ok"],first)
        self.assertEqual(requests,[(0,20)])
        self.assertEqual(first["applied"],1)
        connection=db.get_conn()
        try:
            self.assertEqual(connection.execute("SELECT count(*) FROM customers").fetchone()[0],1)
            self.assertEqual(connection.execute("SELECT count(*) FROM events").fetchone()[0],1)
            self.assertEqual(connection.execute("SELECT count(*) FROM tasks").fetchone()[0],1)
            self.assertEqual(connection.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            inbound=dict(connection.execute("SELECT * FROM email_inbound").fetchone())
            self.assertEqual(inbound["imap_uidvalidity"],"lanjingchemical-v1")
            self.assertEqual(json.loads(inbound["to_json"]),["info@lanjingchemical.com"])
            contact=dict(connection.execute("SELECT * FROM contacts").fetchone())
            self.assertIn("lanjingchemical.com",contact["notes"])
            event=dict(connection.execute("SELECT * FROM events").fetchone())
            self.assertEqual(event["source"],"lanjingchemical.com website form")
            state=dict(connection.execute(
                "SELECT * FROM website_inquiry_sync_state WHERE scope=?",
                ("website_inquiry:lanjingchemical.com",)
            ).fetchone())
            self.assertEqual(state["last_remote_id"],1)
            self.assertEqual(state["bootstrap_completed"],1)
            self.assertIsNone(connection.execute(
                "SELECT * FROM website_inquiry_sync_state WHERE scope='website_inquiry:luokechem.com'"
            ).fetchone())
            note=dict(connection.execute(
                "SELECT * FROM crm_notifications WHERE kind='website_inquiry_received'"
            ).fetchone())
            self.assertIn("官网询盘",note["title"])
        finally:
            connection.close()

        second=WIS.sync_once(fetcher=lambda after,*,limit:{
            "ok":True,"schema_ready":True,"max_id":1,"records":[]})
        self.assertEqual(second["applied"],0)
        self.assertEqual(WIS.status()["counts"]["applied"],1)

    def test_invalid_customer_goes_to_manual_review_without_send(self):
        result=WIS.sync_once(fetcher=lambda after,*,limit:{
            "ok":True,"schema_ready":True,"max_id":2,
            "records":[self.form(2,email="bad")],
        })
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["needs_review"],1)
        conn=db.get_conn()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM website_inbound WHERE status='needs_review'").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        finally:
            conn.close()

    def test_sample_request_preserves_distinct_intent(self):
        sample = self.form(8, content=(
            'Inquiry Type: Sample Request\nProduct / Grade: HALS-770\n'
            'Sample Quantity: 200 g\nShipping Country: India\n'
            'Shipping Address: Nashik\nApplication / Specification: Silicone rubber'))
        result = WIS.sync_once(fetcher=lambda after, *, limit: {
            'ok': True, 'schema_ready': True, 'max_id': 8, 'records': [sample]})
        self.assertTrue(result['ok'], result)
        conn = db.get_conn()
        try:
            event = conn.execute('SELECT event_type,intent,subject,body FROM events LIMIT 1').fetchone()
            self.assertEqual(event['event_type'], '样品申请')
            self.assertEqual(event['intent'], '样品申请')
            self.assertIn('Sample Quantity: 200 g', event['body'])
            self.assertIn('官网样品申请', event['subject'])
        finally:
            conn.close()

    def test_attachment_metadata_and_private_token_safety(self):
        token = 'a' * 32 + '.pdf'
        body = 'Inquiry Type: Quote\nWebsite Attachment: old TDS.pdf (1234 bytes)\nWebsite Attachment Token: ' + token
        self.assertEqual(WIS.attachment_details(body)['token'], token)
        self.assertIsNone(WIS.attachment_details('Website Attachment Token: ../../secret.php'))
        self.assertIsNone(WIS.attachment_details('Website Attachment Token: ' + 'z' * 32 + '.pdf'))
        self.assertIsNone(WIS.attachment_details('Website Attachment Token: ' + 'a' * 32 + '.exe'))
        with self.assertRaises(WIS.WebsiteInquirySyncError):
            WIS.fetch_private_attachment('../../secret')

    def test_attachment_download_requires_signed_employee_and_registered_message(self):
        token = 'b' * 32 + '.pdf'
        sample = self.form(9, content=(
            'Inquiry Type: Sample Request\nSample Quantity: 200 g\n'
            'Shipping Country: India\nWebsite Attachment: old TDS.pdf (10 bytes)\n'
            'Website Attachment Token: ' + token))
        result = WIS.sync_once(fetcher=lambda after, *, limit: {
            'ok': True, 'schema_ready': True, 'max_id': 9, 'records': [sample]})
        self.assertTrue(result['ok'], result)
        unauth = SimpleNamespace(state=SimpleNamespace())
        employee = SimpleNamespace(state=SimpleNamespace(
            crm_user_id='usr_alex',crm_native_signed_admin=True))
        with self.assertRaises(HTTPException) as error:
            WEB_ROUTER.download_website_attachment(9, unauth)
        self.assertEqual(error.exception.status_code, 401)
        with self.assertRaises(HTTPException) as error:
            WEB_ROUTER.download_website_attachment(10, employee)
        self.assertEqual(error.exception.status_code, 404)
        with patch.object(WEB_ROUTER.WIS, 'fetch_private_attachment', return_value=b'%PDF-1.4\n') as pull:
            response = WEB_ROUTER.download_website_attachment(9, employee)
        pull.assert_called_once_with(token)
        self.assertEqual(response.body, b'%PDF-1.4\n')
        iris = SimpleNamespace(state=SimpleNamespace(
            crm_user_id='usr_fake_other_sales',crm_native_signed_admin=False))
        with self.assertRaises(HTTPException) as cross:
            WEB_ROUTER.download_website_attachment(9, iris)
        self.assertEqual(cross.exception.status_code,404)
        self.assertIn('attachment;', response.headers['content-disposition'])
        self.assertEqual(response.headers['cache-control'], 'no-store, private')

    def test_wrong_remote_root_rejected_before_ssh(self):
        config={
            "SSH_HOST":"not-used.test","SSH_PORT":"22",
            "SSH_USER":"agent","SSH_KEY":"/not-used",
            "REMOTE_ROOT":"/home/luoke/public_html",
        }
        with patch.object(WIS,"_load_deploy_env",return_value=config):
            with self.assertRaisesRegex(WIS.WebsiteInquirySyncError,"non-Lanjing remote root"):
                WIS._fetch_remote(None,limit=1)


if __name__=="__main__":
    unittest.main()
