"""Mock IMAP scans, synthetic Ed25519 keys; never touch real email/Keychain."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization
from starlette.requests import Request
from starlette.responses import JSONResponse

import db
import iris_email_bridge as IRIS
import multi_sales_imap_attestation_m710 as SIG
import multi_sales_inbound as INBOUND
import multi_sales_mailbox as MAIL


def seed():
    return Ed25519PrivateKey.generate().private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption())


class SignedIMAPBatchTests(unittest.TestCase):
    def setUp(self):
        self.secret=seed()
        self.public=SIG.public_key_b64(self.secret)
        self.now=int(time.time())
        self.nonce=SIG.nonce()
        self.scan={"ok":True,"status":"scanned","uidvalidity":"gen-103",
                   "folder":"INBOX","after_uid":10,"records":[
                       {"uid":"11","kind":"reply","from_addr":"fiction@example.test",
                        "subject":"Synthetic inquiry"}]}
        self.params={"private_seed":self.secret,
                     "account_id":"mail_iris_fake",
                     "mailbox_id":"iris@lanjingchemical.com",
                     "endpoint":"/imap/replies",
                     "request_nonce":self.nonce,"folder":"INBOX",
                     "after_uid":10,"issued_at":self.now}

    def verify(self,scan,**overrides):
        args={"public_b64":self.public,
              "expected_account_id":"mail_iris_fake",
              "expected_mailbox_id":"iris@lanjingchemical.com",
              "endpoint":"/imap/replies","request_nonce":self.nonce,
              "folder":"INBOX","after_uid":10,"now":self.now}
        args.update(overrides)
        return SIG.verify_scan(scan,**args)

    def test_genuine_mailbox_signs_and_crm_verifies_without_secret(self):
        signed=SIG.sign_scan(self.scan,**self.params)
        self.assertTrue(self.verify(signed)["verified"])
        self.assertEqual(signed["records"],self.scan["records"])
        self.assertNotIn(base64.b64encode(self.secret).decode(),
                         json.dumps(signed))

    def test_tampering_wrong_mailbox_account_stream_and_replay_rejected(self):
        signed=SIG.sign_scan(self.scan,**self.params)
        for field,bad in (
            ("records",[]),("uidvalidity","gen-104"),
            ("status","non-imap-result")):
            with self.subTest(field=field):
                with self.assertRaises(SIG.AttestationError):
                    self.verify({**signed,field:bad})
        for override in (
            {"expected_account_id":"mail_other"},
            {"expected_mailbox_id":"alex@lanjingchemical.com"},
            {"endpoint":"/imap/bounces"},
            {"request_nonce":SIG.nonce()},
            {"after_uid":11},
            {"folder":"JUNK"},
            {"now":self.now+SIG.MAX_AGE+1},
            {"now":self.now-SIG.MAX_AGE-1},
            {"public_b64":SIG.public_key_b64(seed())},
        ):
            with self.subTest(override=override):
                with self.assertRaises(SIG.AttestationError):
                    self.verify(signed,**override)
        with self.assertRaises(SIG.AttestationError):
            self.verify({**signed,"attestation":{
                **signed["attestation"],"signature":"invalid-signature"}})

    def test_no_unsigned_or_invalid_scan_can_be_mislabeled_authenticated(self):
        with self.assertRaises(SIG.AttestationError):
            self.verify(self.scan)
        with self.assertRaises(SIG.AttestationError):
            SIG.sign_scan({**self.scan,"records":"not array"},**self.params)
        with self.assertRaises(SIG.AttestationError):
            SIG.sign_scan(self.scan,**{**self.params,"mailbox_id":"other@example.test"})


class AccountConsumerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="lanjing_imap_m710_")
        self.addCleanup(self.tmp.cleanup)
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.conn.execute("""INSERT INTO crm_users(
            id,username,display_name,role,status)
            VALUES('usr_iris','iris@lanjingchemical.com','Synthetic','sales','active')""")
        self.conn.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('mail_iris_fake','LANJING','email','iris@lanjingchemical.com',
                   'verified',1)""")
        self.conn.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,active,permission,is_default)
            VALUES('usr_iris','mail_iris_fake',1,'owner',1)""")
        self.conn.execute("""INSERT INTO mailbox_transport_profiles(
            mailbox_account_id,status,transport_key)
            VALUES('mail_iris_fake','ready','http://127.0.0.1:4193')""")
        self.conn.execute("""INSERT INTO crm_user_preferences(
            user_id,default_email_account_id)
            VALUES('usr_iris','mail_iris_fake')""")
        self.secret=seed()
        self.path=Path(self.tmp.name)/"pins.json"
        self.path.write_text(json.dumps({
            "version":SIG.VERSION,
            "accounts":{"mail_iris_fake":SIG.public_key_b64(self.secret)}}))
        self.env=patch.dict(os.environ,{
            "LANJING_IMAP_TRUSTED_KEYS_FILE":str(self.path),
            "LANJING_IMAP_ATTESTATION_REQUIRE_SIGNED":"1"})
        self.env.start();self.addCleanup(self.env.stop)

    def transport(self,*,mutate=None,sign=True,replay=False):
        cached=[]
        def handler(request):
            if request.url.path=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING",
                    "mailbox_id":"iris@lanjingchemical.com"})
            if request.url.path=="/imap/bootstrap":
                return httpx.Response(200,json={
                    "ok":True,"uidvalidity":"gen-103","after_uid":10})
            if request.url.path!="/imap/replies":
                raise AssertionError("unsupported test route")
            payload=json.loads(request.content)
            body={"ok":True,"uidvalidity":"gen-103",
                  "folder":"INBOX","after_uid":payload["after_uid"],"records":[
                {"uid":"11","kind":"reply","subject":"Fictional buyer"}]}
            if sign:
                if replay and cached:
                    body=cached[0]
                else:
                    body=SIG.sign_scan(
                        body,private_seed=self.secret,
                        account_id="mail_iris_fake",
                        mailbox_id="iris@lanjingchemical.com",
                        endpoint="/imap/replies",
                        request_nonce=payload["receipt_nonce"],
                        folder=payload["folder"],after_uid=payload["after_uid"])
                    cached.append(body)
            if mutate:
                body=mutate(body)
            return httpx.Response(200,json=body)
        return MAIL.EmailAccountTransport(
            transport=httpx.MockTransport(handler),allowed_ports={4193})

    def read(self,transport):
        return INBOUND.read_batch(
            self.conn,owner_user_id="usr_iris",
            account_id="mail_iris_fake",stream="replies",transport=transport)

    def test_signed_account_batch_verified_no_cursor_write(self):
        result=self.read(self.transport())
        self.assertTrue(result["attestation_verified"])
        self.assertEqual(result["attestation_version"],SIG.VERSION)
        self.assertFalse(result["processed"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_account_message_receipts"
            ).fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_account_sync_cursors"
            ).fetchone()[0],0)

    def test_unsigned_downgrade_or_mutated_batch_fails_before_cursor(self):
        with self.assertRaises(INBOUND.InboundIdentityError):
            self.read(self.transport(sign=False))
        with self.assertRaises(INBOUND.InboundIdentityError):
            self.read(self.transport(
                mutate=lambda x:{**x,"records":[
                    {"uid":"11","kind":"reply","subject":"Tampered"}]}))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_account_message_receipts"
            ).fetchone()[0],0)

    def test_replay_of_signed_batch_with_new_nonce_rejected(self):
        client=self.transport(replay=True)
        self.assertTrue(self.read(client)["attestation_verified"])
        with self.assertRaises(INBOUND.InboundIdentityError):
            self.read(client)

    def test_legacy_compat_reports_unsigned_without_authentication(self):
        with patch.dict(os.environ,{
            "LANJING_IMAP_ATTESTATION_REQUIRE_SIGNED":"0"}):
            result=self.read(self.transport(sign=False))
        self.assertFalse(result["attestation_verified"])
        self.assertEqual(result["attestation_version"],"legacy_unsigned")

    def test_per_account_public_policy_blocks_unsigned_downgrade(self):
        self.path.write_text(json.dumps({
            "version":SIG.VERSION,
            "accounts":{"mail_iris_fake":SIG.public_key_b64(self.secret)},
            "required_accounts":["mail_iris_fake"]}))
        with patch.dict(os.environ,{
            "LANJING_IMAP_ATTESTATION_REQUIRE_SIGNED":"0"}):
            with self.assertRaises(INBOUND.InboundIdentityError):
                self.read(self.transport(sign=False))
            self.assertTrue(self.read(self.transport())["attestation_verified"])

    def test_wrong_account_public_pin_rejects_foreign_signature(self):
        self.path.write_text(json.dumps({
            "version":SIG.VERSION,
            "accounts":{"mail_iris_fake":SIG.public_key_b64(seed())},
            "required_accounts":["mail_iris_fake"]}))
        with self.assertRaises(INBOUND.InboundIdentityError):
            self.read(self.transport())


class IrisBridgeSigningTests(unittest.TestCase):
    @staticmethod
    def request(path,payload):
        raw=json.dumps(payload).encode()
        async def receive():
            return {"type":"http.request","body":raw,"more_body":False}
        return Request({"type":"http","method":"POST","path":path,
                        "query_string":b"","headers":[]},
                       receive=receive)

    def test_bridge_signs_only_successful_imap_scan_after_source(self):
        secret=seed()
        async def source(request):
            await request.json()
            return JSONResponse({
                "ok":True,"uidvalidity":"gen-301",
                "folder":"INBOX","after_uid":6,
                "records":[{"uid":"7","kind":"reply"}]})
        nonce=SIG.nonce()
        fake=SimpleNamespace(imap_replies=source)
        with (patch.object(IRIS,"SOURCE",fake),
              patch.object(IRIS,"ATTESTATION_SEED",secret),
              patch.object(IRIS,"_attestation_account_id",
                           return_value="mail_iris_fake")):
            req=self.request("/imap/replies",{
                "folder":"INBOX","after_uid":6,
                "limit":25,"receipt_nonce":nonce})
            response=asyncio.run(IRIS.imap_action(req))
        self.assertEqual(response.status_code,200)
        signed=json.loads(response.body)
        self.assertTrue(SIG.verify_scan(
            signed,public_b64=SIG.public_key_b64(secret),
            expected_account_id="mail_iris_fake",
            expected_mailbox_id="iris@lanjingchemical.com",
            endpoint="/imap/replies",request_nonce=nonce,
            folder="INBOX",after_uid=6)["verified"])

    def test_bridge_unsigned_compat_does_not_claim_signature(self):
        async def source(request):
            await request.json()
            return JSONResponse({"ok":True,"uidvalidity":"gen-302",
                                 "records":[]})
        fake=SimpleNamespace(imap_replies=source)
        with (patch.object(IRIS,"SOURCE",fake),
              patch.object(IRIS,"ATTESTATION_SEED",seed())):
            response=asyncio.run(IRIS.imap_action(
                self.request("/imap/replies",{
                    "folder":"INBOX","after_uid":0})))
        self.assertNotIn("attestation",json.loads(response.body))

    def test_bridge_keychain_private_seed_is_loaded_without_env_secret(self):
        secret=seed()
        encoded=base64.b64encode(secret).decode("ascii")+"\n"
        def fake_reader(service,account):
            self.assertEqual(service,IRIS.ATTESTATION_SERVICE)
            self.assertEqual(account,IRIS.EMAIL)
            return secret
        with patch.dict(os.environ,{
            "LANJING_IRIS_IMAP_ATTESTATION_ENABLED":"1"}):
            self.assertEqual(
                IRIS._load_attestation_seed(reader=fake_reader),secret)
        with patch.dict(os.environ,{
            "LANJING_IRIS_IMAP_ATTESTATION_ENABLED":"0"}):
            self.assertIsNone(
                IRIS._load_attestation_seed(reader=fake_reader))


if __name__=="__main__":
    unittest.main()
