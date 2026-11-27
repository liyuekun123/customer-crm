"""HMAC and owner-scoping integration on isolated fictional SQLite only."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import db
import email_engagement_service as ENG
import email_outbox_service as OUTBOX
import router_email_engagement as API


class FakeRequest:
    def __init__(self, body, headers):
        self._body = body
        self.headers = headers
    async def body(self):
        return self._body


class RouterEngagementTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="engagement_api_test_")
        self.path=Path(self.tmp.name)/"synthetic.db"
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        for n in ("alex","iris"):
            self.conn.execute(
                "INSERT OR REPLACE INTO crm_users(id,username,display_name,role,status)"
                " VALUES(?,?,?,?, 'active')",
                ("usr_"+n,n,n,"admin" if n=="alex" else "sales"))
            self.conn.execute(
                "INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",
                ("CUS-"+n,n+" example plastics","usr_"+n))
            self.conn.execute(
                "INSERT INTO contacts(id,customer_id,name,email) VALUES(?,?,?,?)",
                ("CON-"+n,"CUS-"+n,n,n+"@example.test"))
        self.conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,contact_id,sales_owner_user_id,
                status,approval_status,to_addr,subject,body_text)
               VALUES('EML-ROUTER','CUS-alex','CON-alex','usr_alex',
                'awaiting_approval','awaiting_approval',
                'alex@example.test','Synthetic email','A product document is available.')""")
        ENG.migrate_empty_schema(self.conn)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def connection(self):
        conn=sqlite3.connect(self.path)
        conn.row_factory=sqlite3.Row
        return conn

    @staticmethod
    def actor(user):
        return SimpleNamespace(state=SimpleNamespace(
            crm_user_id="usr_"+user,crm_user_role="sales"))

    def test_prepare_rejects_stale_approval_hash_before_publishing(self):
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1"}),
              patch.object(API,"get_conn",side_effect=self.connection),
              patch.object(API,"_own_email",return_value={"content_hash":"a"*64}),
              patch.object(API.OUTBOX,"compute_content_hash",return_value="a"*64),
              patch.object(API.ENG,"prepare") as publish):
            with self.assertRaises(HTTPException) as caught:
                API.prepare_email_tracking(
                    "EML-ROUTER",self.actor("alex"),
                    API.PrepareTrackingIn(expected_content_hash="b"*64))
            self.assertEqual(caught.exception.status_code,409)
            publish.assert_not_called()

    def test_owner_tracking_repair_survives_signature_rebuild_without_approval(self):
        env = {"CRM_MULTI_USER_AUTH":"1",
               "CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
               "CRM_TEST_MODE":"1","CRM_EMAIL_ENGAGEMENT_MODE":"test"}
        with (patch.dict(os.environ,env),
              patch.object(API,"get_conn",side_effect=self.connection),
              patch.object(API,"_ro",side_effect=self.connection),
              patch.object(API,"_own_email",side_effect=lambda conn, actor, email_id:
                           dict(conn.execute(
                               "SELECT * FROM email_outbox WHERE id=?",
                               (email_id,)).fetchone()))):
            original = dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-ROUTER'"
            ).fetchone())
            self.conn.execute(
                "UPDATE email_outbox SET content_hash=? WHERE id='EML-ROUTER'",
                (OUTBOX.compute_content_hash(original),),
            )
            self.conn.commit()
            first = API.prepare_email_tracking(
                "EML-ROUTER",self.actor("alex"),
                API.PrepareTrackingIn(
                    expected_content_hash=OUTBOX.compute_content_hash(original)))
            self.assertFalse(first["email_sent"] if "email_sent" in first else False)
            self.assertTrue(API.email_signals(
                "EML-ROUTER",self.actor("alex"))["tracking_integrity_ok"])

            edited = dict(self.conn.execute(
                "SELECT * FROM email_outbox WHERE id='EML-ROUTER'"
            ).fetchone())
            edited["body_html"] = "<html><body><p>Fresh footer</p></body></html>"
            edited_hash = OUTBOX.compute_content_hash(edited)
            self.conn.execute(
                "UPDATE email_outbox SET body_html=?,content_hash=? WHERE id='EML-ROUTER'",
                (edited["body_html"],edited_hash))
            self.conn.commit()
            detail = API.email_signals("EML-ROUTER",self.actor("alex"))
            self.assertFalse(detail["tracking_integrity_ok"])
            repaired = API.prepare_email_tracking(
                "EML-ROUTER",self.actor("alex"),
                API.PrepareTrackingIn(expected_content_hash=edited_hash))
            self.assertTrue(repaired["reprepared"])
            self.assertTrue(API.email_signals(
                "EML-ROUTER",self.actor("alex"))["tracking_integrity_ok"])
        record=self.conn.execute(
            "SELECT status,approval_status,approved_at,sent_at FROM email_outbox "
            "WHERE id='EML-ROUTER'").fetchone()
        self.assertEqual(tuple(record),("awaiting_approval","awaiting_approval",None,None))

    def test_owner_can_record_policy_evidence_but_not_send(self):
        payload=API.ContactPermissionIn(allowed=True,
            legal_basis="explicit_consent",evidence_ref="fictional-approval-v1")
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
                "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"1"}),
              patch.object(API,"get_conn",side_effect=self.connection)):
            result=API.record_contact_permission("CON-alex",payload,self.actor("alex"))
            self.assertTrue(result["tracking_permission"])
            self.assertFalse(result["approval_or_send_triggered"])
            with self.assertRaises(HTTPException) as err:
                API.record_contact_permission("CON-iris",payload,self.actor("alex"))
            self.assertEqual(err.exception.status_code,404)
        permission=self.conn.execute(
            "SELECT allowed,evidence_ref FROM email_engagement_permissions "
            "WHERE contact_id='CON-alex'").fetchone()
        self.assertEqual(permission[0],1)
        self.assertEqual(permission[1],"fictional-approval-v1")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-ROUTER'").fetchone()[0],
            "awaiting_approval")

    def test_switch_controls_are_scoped_and_customer_off_wins(self):
        env={"CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
             "CRM_EMAIL_ENGAGEMENT_MODE":"off"}
        with (patch.dict(os.environ,env),
              patch.object(API,"_ro",side_effect=self.connection),
              patch.object(API,"get_conn",side_effect=self.connection)):
            self.assertTrue(API.get_global_tracking_switch(
                self.actor("alex"))["global_enabled"])
            with self.assertRaises(HTTPException) as denied:
                API.get_global_tracking_switch(self.actor("iris"))
            self.assertEqual(denied.exception.status_code,403)
            off=API.set_customer_tracking_switch(
                "CUS-alex",API.TrackingSwitchIn(enabled=False),self.actor("alex"))
            self.assertFalse(off["customer_enabled"])
            self.assertFalse(off["effective_enabled"])
            self.assertEqual(off["revoked_existing"],0)
            self.assertTrue(API.get_global_tracking_switch(
                self.actor("alex"))["global_enabled"])
            with self.assertRaises(HTTPException) as denied:
                API.set_customer_tracking_switch(
                    "CUS-alex",API.TrackingSwitchIn(enabled=True),
                    self.actor("iris"))
            self.assertEqual(denied.exception.status_code,404)
            all_off=API.set_global_tracking_switch(
                API.TrackingSwitchIn(enabled=False),self.actor("alex"))
            self.assertFalse(all_off["global_enabled"])
            customer_on=API.set_customer_tracking_switch(
                "CUS-alex",API.TrackingSwitchIn(enabled=True),self.actor("alex"))
            self.assertTrue(customer_on["customer_enabled"])
            self.assertFalse(customer_on["effective_enabled"])
            with self.assertRaises(HTTPException) as denied:
                API.set_global_tracking_switch(
                    API.TrackingSwitchIn(enabled=True),self.actor("iris"))
            self.assertEqual(denied.exception.status_code,403)

    def test_global_on_changes_runtime_and_off_revokes_without_smtp(self):
        env = {"CRM_MULTI_USER_AUTH":"1", "CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
               "CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
               "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1",
               "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"0"}
        with (patch.dict(os.environ, env),
              patch.object(API, "_ro", side_effect=self.connection),
              patch.object(API, "get_conn", side_effect=self.connection)):
            before = API.engagement_status(self.actor("alex"))
            self.assertEqual(before["tracking_mode"], "owner_test")
            activated = API.set_global_tracking_switch(
                API.TrackingSwitchIn(enabled=True), self.actor("alex"))
            self.assertEqual(activated["tracking_mode"], "live")
            self.assertTrue(activated["runtime_enabled"])
            self.assertFalse(activated["sent_email"])
            after = API.engagement_status(self.actor("alex"))
            self.assertEqual(after["tracking_mode"], "live")
            self.assertTrue(after["enabled"])
            API.set_customer_tracking_switch("CUS-alex",
                API.TrackingSwitchIn(enabled=False), self.actor("alex"))
            detail = API.get_customer_tracking_switch("CUS-alex", self.actor("alex"))
            self.assertFalse(detail["effective_enabled"])
            disabled = API.set_global_tracking_switch(
                API.TrackingSwitchIn(enabled=False), self.actor("alex"))
            self.assertEqual(disabled["tracking_mode"], "off")
            self.assertFalse(API.engagement_status(self.actor("alex"))["enabled"])
            self.assertEqual(self.conn.execute("SELECT status FROM email_outbox "
                "WHERE id='EML-ROUTER'").fetchone()[0], "awaiting_approval")

    def test_global_off_revokes_existing_manifest_without_sending(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1",
                                      "CRM_EMAIL_ENGAGEMENT_MODE":"test"}):
            ENG.prepare(self.conn,"EML-ROUTER","usr_alex",
                        base_url="https://tracking.example.test")
        self.conn.commit()
        env={"CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
             "CRM_EMAIL_ENGAGEMENT_MODE":"off"}
        with (patch.dict(os.environ,env),
              patch.object(API,"get_conn",side_effect=self.connection)):
            result=API.set_global_tracking_switch(
                API.TrackingSwitchIn(enabled=False),self.actor("alex"))
            self.assertEqual(result["revoked_existing"],1)
            self.assertFalse(result["sent_email"])
        row=self.conn.execute(
            "SELECT enabled FROM email_engagement_manifests "
            "WHERE email_id='EML-ROUTER'").fetchone()
        self.assertEqual(row[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-ROUTER'").fetchone()[0],
            "awaiting_approval")

    def test_contact_permission_read_is_owner_scoped_and_does_not_grant(self):
        env={"CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
             "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"1"}
        with (patch.dict(os.environ,env),
              patch.object(API,"_ro",side_effect=self.connection)):
            blank=API.contact_tracking_permission("CON-alex",self.actor("alex"))
            self.assertTrue(blank["schema_ready"])
            self.assertIsNone(blank["permission"])
            self.assertFalse(blank["can_grant_now"])
            with self.assertRaises(HTTPException) as hidden:
                API.contact_tracking_permission("CON-iris",self.actor("alex"))
            self.assertEqual(hidden.exception.status_code,404)
        with (patch.dict(os.environ,env),
              patch.object(API,"get_conn",side_effect=self.connection)):
            API.record_contact_permission("CON-alex",API.ContactPermissionIn(
                allowed=True,legal_basis="explicit_consent",
                evidence_ref="fictional-owner-consent"),self.actor("alex"))
        with (patch.dict(os.environ,env),
              patch.object(API,"_ro",side_effect=self.connection)):
            saved=API.contact_tracking_permission("CON-alex",self.actor("alex"))
            self.assertEqual(saved["permission"]["allowed"],1)
            self.assertEqual(saved["permission"]["evidence_ref"],
                             "fictional-owner-consent")
            with self.assertRaises(HTTPException) as hidden:
                API.contact_tracking_permission("CON-alex",self.actor("iris"))
            self.assertEqual(hidden.exception.status_code,404)

    def test_policy_rejects_grant_when_not_approved(self):
        payload=API.ContactPermissionIn(allowed=True,
            legal_basis="explicit_consent",evidence_ref="fictional-approval-v1")
        with patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
                "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"0"}):
            with self.assertRaises(HTTPException) as err:
                API.record_contact_permission("CON-alex",payload,self.actor("alex"))
            self.assertEqual(err.exception.status_code,423)

    def test_owner_self_test_permission_never_grants_other_contact(self):
        self.conn.execute(
            "INSERT INTO customers(id,name,owner_user_id) VALUES"
            "('CUS-0281','Synthetic self mailbox','usr_alex')")
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email) VALUES"
            "('CON-0405','CUS-0281','Self','liyuekunqd@gmail.com')")
        self.conn.commit()
        config={
            "CRM_MULTI_USER_AUTH":"1",
            "CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
            "CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
            "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1",
            "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"0",
            "CRM_ENGAGEMENT_OWNER_TEST_EMAIL":"liyuekunqd@gmail.com",
            "CRM_ENGAGEMENT_OWNER_TEST_CUSTOMER":"CUS-0281",
            "CRM_ENGAGEMENT_OWNER_TEST_CONTACT":"CON-0405",
            "CRM_ENGAGEMENT_OWNER_TEST_OWNER":"usr_alex",
        }
        payload=API.ContactPermissionIn(
            allowed=True,legal_basis="explicit_consent",
            evidence_ref="owner-authorized-self-email-test")
        with (patch.dict(os.environ,config),
              patch.object(API,"get_conn",side_effect=self.connection)):
            good=API.record_contact_permission("CON-0405",payload,self.actor("alex"))
            self.assertTrue(good["tracking_permission"])
            with self.assertRaises(HTTPException) as rejected:
                API.record_contact_permission("CON-alex",payload,self.actor("alex"))
            self.assertEqual(rejected.exception.status_code,423)
        with self.connection() as verify:
            self.assertIsNone(verify.execute(
                "SELECT 1 FROM email_engagement_permissions WHERE "
                "contact_id='CON-alex'").fetchone())

    def test_permission_read_grant_availability_is_only_self_test_contact(self):
        self.conn.execute(
            "INSERT INTO customers(id,name,owner_user_id) VALUES"
            "('CUS-0281','Synthetic self mailbox','usr_alex')")
        self.conn.execute(
            "INSERT INTO contacts(id,customer_id,name,email) VALUES"
            "('CON-0405','CUS-0281','Self','liyuekunqd@gmail.com')")
        self.conn.commit()
        env={
            "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
            "CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
            "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1",
            "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"0",
            "CRM_ENGAGEMENT_OWNER_TEST_EMAIL":"liyuekunqd@gmail.com",
            "CRM_ENGAGEMENT_OWNER_TEST_CUSTOMER":"CUS-0281",
            "CRM_ENGAGEMENT_OWNER_TEST_CONTACT":"CON-0405",
            "CRM_ENGAGEMENT_OWNER_TEST_OWNER":"usr_alex",
        }
        with (patch.dict(os.environ,env),
              patch.object(API,"_ro",side_effect=self.connection)):
            self.assertTrue(API.contact_tracking_permission(
                "CON-0405",self.actor("alex"))["can_grant_now"])
            self.assertFalse(API.contact_tracking_permission(
                "CON-alex",self.actor("alex"))["can_grant_now"])

    def test_owner_self_test_status_is_disabled_for_iris(self):
        env={
            "CRM_MULTI_USER_AUTH":"1",
            "CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
            "CRM_EMAIL_ENGAGEMENT_MODE":"owner_test",
            "CRM_EMAIL_ENGAGEMENT_EDGE_READY":"1",
            "CRM_ENGAGEMENT_OWNER_TEST_EMAIL":"liyuekunqd@gmail.com",
            "CRM_ENGAGEMENT_OWNER_TEST_CUSTOMER":"CUS-0281",
            "CRM_ENGAGEMENT_OWNER_TEST_CONTACT":"CON-0405",
            "CRM_ENGAGEMENT_OWNER_TEST_OWNER":"usr_alex",
        }
        with (patch.dict(os.environ,env),
              patch.object(API,"_ro",side_effect=self.connection)):
            self.assertTrue(API.engagement_status(self.actor("alex"))["enabled"])
            self.assertFalse(API.engagement_status(self.actor("iris"))["enabled"])

    def test_cloudflare_backlog_is_visible_only_to_owner(self):
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
                "CRM_ENGAGEMENT_OWNER_TEST_OWNER":"usr_alex"}),
              patch.object(API,"_ro",side_effect=self.connection),
              patch.object(API.EDGE,"sync_status",return_value={
                  "counts":{"pending":2,"failed":1},"oldest_pending_utc":"2026-11-17T07:00:00Z",
                  "last_synced_utc":None}) as cloud):
            with self.assertRaises(HTTPException) as err:
                API.edge_sync_status(self.actor("iris"))
            self.assertEqual(err.exception.status_code,403)
            self.assertEqual(cloud.call_count,0)
            status=API.edge_sync_status(self.actor("alex"))
            self.assertEqual(status["counts"]["pending"],2)
            self.assertEqual(cloud.call_count,1)

    def test_customer_signal_read_rejects_other_owner_even_if_customer_exists(self):
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1"}),
              patch.object(API,"_ro",side_effect=self.connection)):
            with self.assertRaises(HTTPException) as err:
                API.customer_signals("CUS-iris",self.actor("alex"))
            self.assertEqual(err.exception.status_code,404)
            own=API.customer_signals("CUS-alex",self.actor("alex"))
            self.assertEqual(own["signals"],[])
            self.assertEqual(own["email_rollups"],[])
            self.assertFalse(own["is_buyer_statement"])

    def test_sent_rollups_only_for_original_owner_and_bound_mailbox(self):
        self.conn.execute(
            "INSERT INTO channel_accounts(id,company_id,channel,address_normalized)"
            " VALUES('synthetic-owner-mailbox','synthetic-company',"
            "'email','alex@example.test')")
        self.conn.execute(
            "INSERT INTO events(id,customer_id,contact_id,channel,direction,subject)"
            " VALUES('EVT-ROUTER','CUS-alex','CON-alex','email','out',"
            "'Synthetic email')")
        with patch.dict(os.environ,{
                "CRM_TEST_MODE":"1","CRM_EMAIL_ENGAGEMENT_MODE":"test"}):
            ENG.prepare(self.conn,"EML-ROUTER","usr_alex",
                        base_url="https://tracking.example.test")
        self.conn.execute(
            "UPDATE email_outbox SET status='sent',sent_at=?,"
            "mailbox_account_id='synthetic-owner-mailbox',crm_event_id='EVT-ROUTER' "
            "WHERE id='EML-ROUTER'",
            (ENG.utc_now(),))
        self.conn.execute(
            "UPDATE email_engagement_rollups SET open_requests=4,"
            "unique_open_windows=2,click_requests=2,qualified_clicks=2,"
            "unique_clicked_links=1 WHERE email_id='EML-ROUTER'")
        self.conn.commit()
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1"}),
              patch.object(API,"_ro",side_effect=self.connection)):
            own=API.customer_signals("CUS-alex",self.actor("alex"))
            self.assertFalse(own["is_buyer_statement"])
            self.assertEqual(len(own["email_rollups"]),1)
            self.assertEqual(own["email_rollups"][0]["email_id"],"EML-ROUTER")
            self.assertEqual(own["email_rollups"][0]["crm_event_id"],"EVT-ROUTER")
            self.assertEqual(own["email_rollups"][0]["open_requests"],4)
            self.assertEqual(own["email_rollups"][0]["qualified_clicks"],2)
            self.assertEqual(API.customer_signals(
                "CUS-iris",self.actor("iris"))["email_rollups"],[])
            with self.assertRaises(HTTPException) as denied:
                API.customer_signals("CUS-alex",self.actor("iris"))
            self.assertEqual(denied.exception.status_code,404)

        # Unbound legacy mail is never shown as a personally attributable
        # signed-owner engagement summary, even if a manifest already exists.
        self.conn.execute(
            "UPDATE email_outbox SET mailbox_account_id=NULL WHERE id='EML-ROUTER'")
        self.conn.commit()
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1"}),
              patch.object(API,"_ro",side_effect=self.connection)):
            self.assertEqual(API.customer_signals(
                "CUS-alex",self.actor("alex"))["email_rollups"],[])

    def test_permission_expiration_normalized_to_utc(self):
        future=dt.datetime.now(dt.timezone.utc)+dt.timedelta(days=10)
        source=future.astimezone(dt.timezone(dt.timedelta(hours=8)))
        payload=API.ContactPermissionIn(
            allowed=True,legal_basis="explicit_consent",
            evidence_ref="fictional-expiring-evidence",
            expires_at_utc=source.isoformat())
        with (patch.dict(os.environ,{
                "CRM_MULTI_USER_AUTH":"1","CRM_EMPLOYEE_WORKSPACE_ENABLED":"1",
                "CRM_EMAIL_ENGAGEMENT_POLICY_APPROVED":"1"}),
              patch.object(API,"get_conn",side_effect=self.connection)):
            API.record_contact_permission("CON-alex",payload,self.actor("alex"))
        stored=self.conn.execute(
            "SELECT expires_at_utc FROM email_engagement_permissions "
            "WHERE contact_id='CON-alex'").fetchone()[0]
        self.assertTrue(stored.endswith("+00:00"))
        self.assertEqual(dt.datetime.fromisoformat(stored),
                         future.replace(microsecond=0))

    def test_hmac_rejects_unknown_sender_then_accepts_fictional_sent_mail(self):
        with patch.dict(os.environ,{
                "CRM_TEST_MODE":"1","CRM_EMAIL_ENGAGEMENT_MODE":"test"}):
            ENG.prepare(self.conn,"EML-ROUTER","usr_alex",
                        base_url="https://tracking.example.test")
            row=self.conn.execute("SELECT body_html FROM email_outbox "
                                  "WHERE id='EML-ROUTER'").fetchone()
            token=re.search(r"/o/([A-Za-z0-9_-]+)",row[0]).group(1)
            self.conn.execute(
                "UPDATE email_outbox SET status='sent',sent_at=?,smtp_message_id=? "
                "WHERE id='EML-ROUTER'",
                (ENG.utc_now(),"<router-test@test.invalid>"))
            self.conn.commit()
            body=json.dumps({"event_id":"synthetic-open-0001","token":token,
                "kind":"open","occurred_at_utc":ENG.utc_now(),
                "method":"GET","bot_suspected":True},separators=(",",":")).encode()
            when=str(int(dt.datetime.now(dt.timezone.utc).timestamp()))
            secret="S"*48
            sig=hmac.new(secret.encode(),when.encode()+b"."+body,
                         hashlib.sha256).hexdigest()
            async def invoke(signature):
                req=FakeRequest(body,{
                    "X-Engagement-Timestamp":when,"X-Engagement-Signature":signature})
                return await API.receive_edge_observation(req)
            with (patch.dict(os.environ,{"CRM_ENGAGEMENT_INGEST_SECRET":secret}),
                  patch.object(API,"get_conn",side_effect=self.connection)):
                with self.assertRaises(HTTPException) as err:
                    asyncio.run(invoke("0"*64))
                self.assertEqual(err.exception.status_code,401)
                result=asyncio.run(invoke(sig))
                self.assertTrue(result["accepted"])
                self.assertFalse(result["duplicate"])
                self.assertTrue(asyncio.run(invoke(sig))["duplicate"])
            self.assertEqual(self.conn.execute(
                "SELECT count(*) FROM email_engagement_observations").fetchone()[0],1)

    def test_signed_hash_only_replay_without_raw_token(self):
        with patch.dict(os.environ,{
                "CRM_TEST_MODE":"1","CRM_EMAIL_ENGAGEMENT_MODE":"test"}):
            ENG.prepare(self.conn,"EML-ROUTER","usr_alex",
                        base_url="https://tracking.example.test")
            token_hash=self.conn.execute(
                "SELECT token_hash FROM email_engagement_tokens WHERE email_id='EML-ROUTER'").fetchone()[0]
            self.conn.execute(
                "UPDATE email_outbox SET status='sent',sent_at=?,smtp_message_id=? "
                "WHERE id='EML-ROUTER'",(ENG.utc_now(),"<hash-only@test.invalid>"))
            self.conn.commit()
            body=json.dumps({"event_id":"cloudflare-hash-0001","token_hash":token_hash,
                "kind":"open","occurred_at_utc":ENG.utc_now(),"method":"GET"}).encode()
            when=str(int(dt.datetime.now(dt.timezone.utc).timestamp()))
            secret="S"*48
            sig=hmac.new(secret.encode(),when.encode()+b"."+body,
                         hashlib.sha256).hexdigest()
            req=FakeRequest(body,{"X-Engagement-Timestamp":when,
                                  "X-Engagement-Signature":sig})
            with (patch.dict(os.environ,{"CRM_ENGAGEMENT_INGEST_SECRET":secret}),
                  patch.object(API,"get_conn",side_effect=self.connection)):
                result=asyncio.run(API.receive_edge_observation(req))
                self.assertTrue(result["accepted"])
                self.assertTrue(asyncio.run(API.receive_edge_observation(req))["duplicate"])
            self.assertEqual(self.conn.execute(
                "SELECT count(*) FROM email_engagement_observations").fetchone()[0],1)


if __name__=="__main__":
    unittest.main()
