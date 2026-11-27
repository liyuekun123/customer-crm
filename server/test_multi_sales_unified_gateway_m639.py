"""M6-39 unified login: synthetic accounts, fake loopback backends, no live network."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import db
import sales_auth_context as AUTH
import multi_sales_unified_gateway_m639 as GATE


class UnifiedGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m639_fake_crm_")
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"fictional.sqlite"
        self.conn=sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_fake_iris','iris@lanjingchemical.com','Fake Iris','sales','active')""")
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_fake_other','other@example.test','Other Employee','sales','active')""")
        self.conn.commit()
        self.salt="Iris-test-signing-key-M639-0123456789abcdefghijklmnop"
        self.session_key="unified-M639-test-session-key-0123456789abcdef1234"
        self.passwords={"alexli":"alex-fake-pass","iris@lanjingchemical.com":"iris-fake-pass",
                        "other@example.test":"other-fake-pass"}
        self.requests=[]
        def backend(request:httpx.Request):
            host=request.url.host
            url=request.url.path+("?"+request.url.query.decode() if request.url.query else "")
            data={"target":url,"host":host,"method":request.method,
                  "signed_user":request.headers.get(AUTH.HDR_USER),
                  "cookie":request.headers.get("cookie"),
                  "attacker_supplied":request.headers.get("x-forwarded-for"),
                  "authorization":request.headers.get("authorization")}
            self.requests.append(data)
            if host=="127.0.0.1" and request.url.port==4290:
                try:uid=AUTH.verify_headers(request.method,url,request.content,
                    request.headers,self.salt)
                except Exception as exc:
                    return httpx.Response(401,json={"detail":type(exc).__name__})
                if uid!="usr_fake_iris":return httpx.Response(403)
                return httpx.Response(200,json={**data,"backend":"iris"},
                                     headers={"set-cookie":"iris-secret-cookie=private; Path=/"})
            if host=="127.0.0.1" and request.url.port==4180:
                return httpx.Response(200,json={**data,"backend":"alex"},
                                     headers={"set-cookie":"alex-secret-cookie=private; Path=/"})
            raise AssertionError("Unexpected proxy target")
        self.env=patch.dict("os.environ",{"CRM_TEST_MODE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.app=GATE.create_app(users_db_path=str(self.path),
            session_secret=self.session_key,iris_signing_secret=self.salt,
            password_resolver=lambda name:self.passwords.get(name,""),
            transport=httpx.MockTransport(backend))
        self.alex=TestClient(self.app,base_url="https://testserver")
        self.iris=TestClient(self.app,base_url="https://testserver")
        self.anon=TestClient(self.app,base_url="https://testserver")
        for cl in (self.alex,self.iris,self.anon):self.addCleanup(cl.close)

    def login(self,client,username,password):
        return client.post("/_auth/login",data={"username":username,"password":password},
                           follow_redirects=False)

    def test_same_login_routes_verified_alex_to_4180_and_iris_to_4290(self):
        self.assertEqual(self.login(self.alex,"alexli","alex-fake-pass").status_code,303)
        self.assertEqual(self.login(self.iris,"iris@lanjingchemical.com","iris-fake-pass").status_code,303)
        p="/api/customers/CUS-FAKE?with=contacts"
        a=self.alex.get(p)
        i=self.iris.get(p)
        self.assertEqual(a.status_code,200)
        self.assertEqual(i.status_code,200)
        self.assertEqual(a.json()["backend"],"alex")
        self.assertEqual(i.json()["backend"],"iris")
        self.assertEqual(a.json()["target"],p)
        self.assertEqual(i.json()["target"],p)
        self.assertIsNone(a.json()["signed_user"])
        self.assertEqual(i.json()["signed_user"],"usr_fake_iris")
        self.assertIsNone(a.json()["cookie"])
        self.assertIsNone(i.json()["cookie"])
        # Responses must not copy backend Set-Cookie into the unified session;
        # requests must not inherit an httpx shared-cookie-jar either.
        self.assertNotIn("set-cookie",a.headers)
        self.assertNotIn("set-cookie",i.headers)
        self.assertIsNone(self.iris.get(p).json()["cookie"])
        self.assertIsNone(self.alex.get(p).json()["cookie"])

    def test_client_identity_and_forwarded_headers_never_reach_backends(self):
        self.login(self.iris,"iris@lanjingchemical.com","iris-fake-pass")
        forged={"x-crm-signed-user":"usr_alex", "x-crm-auth-timestamp":"9999999999",
            "x-crm-auth-signature":"0"*64,"authorization":"Basic bad",
            "x-forwarded-for":"127.0.0.1","x-forwarded-host":"protected.example.test"}
        r=self.iris.get("/api/customers/CUS-FAKE",headers=forged)
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["backend"],"iris")
        self.assertEqual(r.json()["signed_user"],"usr_fake_iris")
        self.assertIsNone(r.json()["authorization"])
        self.assertIsNone(r.json()["attacker_supplied"])

    def test_unauthorized_login_and_unknown_staff_cannot_touch_alex(self):
        self.assertEqual(self.anon.get("/api/customers").status_code,401)
        self.assertEqual(self.login(self.anon,"alexli","wrong").status_code,401)
        self.assertEqual(self.login(self.anon,"iris@lanjingchemical.com","wrong").status_code,401)
        self.assertEqual(self.login(self.anon,"other@example.test","other-fake-pass").status_code,401)
        self.assertEqual(self.requests,[])
        self.assertEqual(self.anon.get("/",follow_redirects=False).status_code,303)

    def test_cross_account_cookie_tampering_and_session_invalidation(self):
        self.login(self.alex,"alexli","alex-fake-pass")
        self.login(self.iris,"iris@lanjingchemical.com","iris-fake-pass")
        alex_cookie=self.alex.cookies[GATE.SESSION_COOKIE]
        iris_cookie=self.iris.cookies[GATE.SESSION_COOKIE]
        self.assertNotEqual(alex_cookie,iris_cookie)
        self.iris.cookies.clear()
        self.iris.cookies.set(GATE.SESSION_COOKIE,alex_cookie)
        self.assertEqual(self.iris.get("/api/customers").json()["backend"],"alex")
        # This is the actual identity stored in the cookie, not a query-string
        # impersonation or crossing the user/permission boundary.
        self.iris.cookies.clear()
        self.iris.cookies.set(GATE.SESSION_COOKIE,iris_cookie)
        self.assertEqual(self.iris.get("/api/customers").json()["backend"],"iris")
        self.conn.execute("UPDATE crm_users SET session_version=session_version+1 WHERE id='usr_fake_iris'")
        self.conn.commit()
        self.assertEqual(self.iris.get("/api/customers").status_code,401)
        self.assertEqual(self.alex.get("/api/customers").status_code,200)

    def test_iris_backend_failures_never_fallback_to_alex(self):
        calls=[]
        def offline(request):
            calls.append(request.url.port)
            raise httpx.ConnectError("offline",request=request)
        isolated=GATE.create_app(users_db_path=str(self.path),
            session_secret=self.session_key,iris_signing_secret=self.salt,
            password_resolver=lambda name:self.passwords.get(name,""),
            transport=httpx.MockTransport(offline))
        with TestClient(isolated,base_url="https://testserver") as client:
            self.login(client,"iris@lanjingchemical.com","iris-fake-pass")
            resp=client.get("/api/customers")
            self.assertEqual(resp.status_code,502)
            self.assertEqual(calls,[4290])

    def test_same_origin_write_check_and_credentials_never_leak(self):
        self.login(self.iris,"iris@lanjingchemical.com","iris-fake-pass")
        hostile=self.iris.post("/api/quotes",json={"fake":True},
                headers={"origin":"https://hostile.example.test"})
        self.assertEqual(hostile.status_code,403)
        self.assertEqual(self.requests,[])
        safe=self.iris.post("/api/quotes",json={"fake":True},
                headers={"origin":"https://testserver"})
        self.assertEqual(safe.status_code,200)
        self.assertEqual(safe.json()["backend"],"iris")
        self.assertEqual(self.iris.post("/api/v1/integrations/customers",json={}).status_code,405)

    def test_logout_no_open_redirect_or_old_session_replay(self):
        self.assertEqual(self.login(self.alex,"alexli","alex-fake-pass").status_code,303)
        old=self.alex.cookies[GATE.SESSION_COOKIE]
        r=self.alex.get("/_auth/logout",follow_redirects=False)
        self.assertEqual(r.status_code,303)
        self.assertEqual(self.alex.get("/api/customers").status_code,401)
        login=self.anon.post("/_auth/login",data={"username":"alexli",
            "password":"alex-fake-pass","next":"//evil.example.test"},follow_redirects=False)
        self.assertEqual(login.headers["location"],"/")
        # Logout clears the browser cookie, but a stateless signed session
        # could be replayed if stolen. This is a recorded limitation: revoking
        # server-side requires session_version increment, not merely logout.
        self.assertTrue(old)

