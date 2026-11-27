"""M722 single-port signed IMAP shadow: fake mailbox peers, no real network."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import db
import iris_email_bridge as BRIDGE
import multi_sales_mail_hub_imap_m722 as SHADOW
import multi_sales_imap_attestation_m710 as ATTEST


ACTORS={"mail_alex_lanjing":("usr_alex","alex@lanjingchemical.com",4192),
        "mail_iris":("usr_iris","iris@lanjingchemical.com",4193)}
SECRET=b"M722-fake-HMAC-secret-never-used-in-production-123"


class SinglePortShadowTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="m722_shadow_fictitious_")
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        self.db=root/"fictional_crm.sqlite3"
        self.pin=root/"public_test_pins.json"
        self.conn=sqlite3.connect(self.db)
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO crm_users(id,username,display_name,role,status)
               VALUES('usr_iris','iris@lanjingchemical.com','Iris','sales','active')""")
        self.conn.execute(
            """INSERT INTO channel_accounts(
                 id,company_id,channel,address_normalized,verification_status,enabled)
               VALUES('mail_iris','LANJING','email',
                      'iris@lanjingchemical.com','verified',1)""")
        self.conn.execute(
            """INSERT INTO user_channel_bindings(
                 user_id,account_id,permission,is_default,active)
               VALUES('usr_iris','mail_iris','owner',1,1)""")
        for aid,(_,mail,port) in ACTORS.items():
            self.conn.execute(
                """INSERT INTO mailbox_transport_profiles(
                   mailbox_account_id,transport_key,status)
                   VALUES(?,?,'ready')""",
                (aid,f"http://127.0.0.1:{port}"))
            self.conn.execute(
                """UPDATE channel_accounts SET verification_status='verified'
                   WHERE id=?""",(aid,))
        self.conn.commit()
        self.addCleanup(self.conn.close)
        self.private={}
        self.public={}
        for aid in ACTORS:
            private=Ed25519PrivateKey.generate()
            self.private[aid]=private.private_bytes(
                serialization.Encoding.Raw,serialization.PrivateFormat.Raw,
                serialization.NoEncryption())
            self.public[aid]=ATTEST.public_key_b64(self.private[aid])
        self.pin.write_text(json.dumps({
            "version":ATTEST.VERSION,"accounts":self.public,
            "required_accounts":list(ACTORS)}))
        key=patch.object(SHADOW.HUB.RECEIPT,"keychain_key",
                         return_value=SECRET)
        key.start();self.addCleanup(key.stop)
        self.backend_calls=[]
        self.swap_mail=None
        self.bad_signature=False
        self.last_source=None

        def upstream(request:httpx.Request):
            self.backend_calls.append((request.url.port,request.url.path))
            route=request.url.path
            source=next((pair for pair in ACTORS.items()
                         if pair[1][2]==request.url.port),None)
            if source is None:return httpx.Response(404)
            aid,(_,mail,_) = source
            if route=="/health":
                return httpx.Response(200,json={
                    "ok":True,"company_id":"LANJING",
                    "mailbox_id":self.swap_mail or mail,
                    "imap_attestation":{
                        "signing_ready":True,"challenge_required_for_signature":True}})
            self.assertIn(route,("/imap/replies","/imap/bounces"))
            params=json.loads(request.content)
            data={"ok":True,"records":[],"folder":params["folder"],
                  "uidvalidity":"fictional-generation",
                  "after_uid":params["after_uid"]}
            signed=ATTEST.sign_scan(
                data,private_seed=self.private[
                    "mail_iris" if self.bad_signature and aid=="mail_alex_lanjing" else aid],
                account_id=aid,mailbox_id=mail,
                endpoint=route,request_nonce=params["receipt_nonce"],
                folder=params["folder"],after_uid=params["after_uid"])
            self.last_source=signed
            return httpx.Response(200,json=signed)

        transport=httpx.MockTransport(upstream)

        async def handler(request):
            return await SHADOW.fetch_signed(
                request,database=self.db,key_file=self.pin,
                transport=transport)

        self.app=Starlette(routes=[Route(
            "/_internal/mailboxes/{account_id}/imap/{stream}",handler,
            methods=["POST"])])
        self.client=TestClient(self.app)
        self.addCleanup(self.client.close)

    @staticmethod
    def payload(*,nonce=None,after=10):
        return {"folder":"INBOX","after_uid":after,"limit":5,
                "receipt_nonce":nonce or ATTEST.nonce()}

    def post(self,aid,*,actor=None,payload=None,headers=None):
        path=SHADOW.target(aid,"replies")
        actor=actor or ACTORS[aid][0]
        raw=json.dumps(payload or self.payload()).encode()
        signed=SHADOW.signed_headers(aid,actor,"replies",raw,key=SECRET)
        return self.client.post(path,data=raw,
                                headers={**signed,**(headers or {}),
                                         "content-type":"application/json"})

    def test_real_bridge_registers_single_port_scoped_route_only(self):
        paths=[r.path for r in BRIDGE.app.routes]
        self.assertIn("/_internal/mailboxes/{account_id}/imap/{stream}",paths)
        self.assertNotIn("/_internal/mailboxes/{account_id}/email/send",paths)

    def test_disabled_in_production_never_reads_an_actual_account(self):
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"0"}):
            result=self.post("mail_alex_lanjing")
        self.assertEqual((result.status_code,result.json()["status"]),
                         (423,"shadow_not_commissioned"))
        self.assertEqual(self.backend_calls,[])

    def test_two_distinct_mailboxes_one_ingress_still_two_pinned_senders(self):
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            for aid,(_,mail,port) in ACTORS.items():
                reply=self.post(aid)
                self.assertEqual(reply.status_code,200,reply.text)
                signed=reply.json()
                self.assertEqual(signed["attestation"]["mailbox_id"],mail)
                self.assertEqual(signed["attestation"]["key_id"],
                                 ATTEST.key_id(self.public[aid]))
                self.assertEqual(reply.headers["cache-control"],"private, no-store")
                self.assertEqual(reply.headers["x-lanjing-m722-verified"],"1")
                self.assertIn((port,"/imap/replies"),self.backend_calls)
        self.assertEqual(len(self.backend_calls),4)

    def test_cross_owner_and_body_tampering_fail_closed_without_fetch(self):
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            cross=self.post("mail_alex_lanjing",actor="usr_iris")
            self.assertEqual(cross.status_code,401)
            body=self.payload()
            raw=json.dumps(body).encode()
            signed=SHADOW.signed_headers(
                "mail_alex_lanjing","usr_alex","replies",raw,key=SECRET)
            body["after_uid"]=body["after_uid"]+1
            changed=json.dumps(body).encode()
            tamper=self.client.post(SHADOW.target("mail_alex_lanjing","replies"),
                                    data=changed,headers=signed)
            self.assertEqual(tamper.status_code,401)
        self.assertEqual(self.backend_calls,[])

    def test_unsigned_expired_or_wrong_method_rejected(self):
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            anon=self.client.post(SHADOW.target("mail_iris","replies"),
                                  json=self.payload())
            self.assertEqual(anon.status_code,401)
            raw=json.dumps(self.payload()).encode()
            old=SHADOW.signed_headers(
                "mail_iris","usr_iris","replies",raw,
                timestamp=int(time.time())-100,key=SECRET)
            expired=self.client.post(SHADOW.target("mail_iris","replies"),
                                     data=raw,headers=old)
            self.assertEqual(expired.status_code,401)
            wrong=self.client.get(SHADOW.target("mail_iris","replies"))
            self.assertEqual(wrong.status_code,405)
            blocked=self.client.post(
                "/_internal/mailboxes/mail_iris/email/send",json={})
            self.assertEqual(blocked.status_code,404)
        self.assertEqual(self.backend_calls,[])

    def test_wrong_physical_identity_or_signature_never_reaches_browser(self):
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            self.swap_mail="incorrect@lanjingchemical.com"
            wrong=self.post("mail_alex_lanjing")
            self.assertEqual(wrong.status_code,503)
            self.assertNotIn("incorrect",wrong.text)
            self.swap_mail=None
            self.bad_signature=True
            mismatch=self.post("mail_alex_lanjing")
            self.assertEqual(mismatch.status_code,503)
            self.assertNotIn("attestation",mismatch.text)

    def test_account_binding_revoked_prevents_any_upstream_request(self):
        self.conn.execute(
            """UPDATE user_channel_bindings SET active=0
               WHERE user_id='usr_iris' AND account_id='mail_iris'""")
        self.conn.commit()
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            denied=self.post("mail_iris")
        self.assertEqual(denied.status_code,401)
        self.assertEqual(self.backend_calls,[])

    def test_wrong_backend_port_fails_without_network(self):
        self.conn.execute(
            """UPDATE mailbox_transport_profiles SET transport_key=?
               WHERE mailbox_account_id='mail_alex_lanjing'""",
            ("http://127.0.0.1:4193",))
        self.conn.commit()
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            denied=self.post("mail_alex_lanjing")
        self.assertEqual(denied.status_code,401)
        self.assertEqual(self.backend_calls,[])

    def test_invalid_nonce_or_uid_never_scans_backend(self):
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            for args in ({"nonce":"short"},{"after":-1},{"after":2**65}):
                denied=self.post("mail_iris",payload=self.payload(**args))
                self.assertEqual(denied.status_code,401,denied.text)
        self.assertEqual(self.backend_calls,[])

    def test_no_real_mail_queue_cursor_or_production_writes(self):
        before=self.conn.total_changes
        files={x.name for x in self.db.parent.iterdir()}
        with patch.dict(os.environ,{SHADOW.ENABLED_ENV:"1"}):
            self.post("mail_alex_lanjing")
            self.post("mail_iris")
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual({x.name for x in self.db.parent.iterdir()},files)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
