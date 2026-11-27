"""M6-57 official HTTPS root is a session-aware, shared Alex/Iris entry point.

Only TestClient + fictional users/SQLite; no real passwords, Cloudflare writes,
customer changes, emails or remote networking.
"""
from __future__ import annotations

import unittest
from fastapi.testclient import TestClient

import auth_gateway as GW
from test_multi_sales_native_gateway_e2e_m640 import NativeEndToEndTests


PUBLIC="https://crm.lanjingchemical.com"


class CanonicalRootLoginTests(unittest.TestCase):
    def setUp(self):
        seed=NativeEndToEndTests(
            "test_two_accounts_one_4181_and_4180_same_business_db")
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        self.seed=seed
        self.alex=TestClient(seed.gateway,base_url=PUBLIC)
        self.iris=TestClient(seed.gateway,base_url=PUBLIC)
        self.guest=TestClient(seed.gateway,base_url=PUBLIC)
        for client in (self.alex,self.iris,self.guest):
            self.addCleanup(client.close)

    def _login(self,client,account,password,next_path="/"):
        return client.post("/_auth/login",
            data={"username":account,"password":password,"next":next_path},
            follow_redirects=False,
            headers={"x-forwarded-proto":"https",
                     "x-forwarded-host":"crm.lanjingchemical.com",
                     "cf-visitor":'{"scheme":"https"}'})

    def test_public_root_without_session_redirects_to_login_and_never_to_8443(self):
        page=self.guest.get("/",follow_redirects=False,
            headers={"x-forwarded-proto":"https",
                     "x-forwarded-host":"crm.lanjingchemical.com"})
        self.assertEqual(page.status_code,303)
        self.assertEqual(page.headers["location"],"/_auth/login?next=%2F")
        self.assertIn("no-store",page.headers["cache-control"])
        self.assertNotIn(":8443",page.headers["location"])
        login=self.guest.get(page.headers["location"],follow_redirects=False)
        self.assertEqual(login.status_code,200)
        self.assertIn('action="/_auth/login"',login.text)
        self.assertIn('name="next" value="/"',login.text)
        self.assertEqual(self.seed.upstream_ports,[])

    def test_both_accounts_login_on_same_canonical_root_and_remain_separate(self):
        for client,username,password in (
                (self.alex,"alexli","fictional-alex"),
                (self.iris,"iris@lanjingchemical.com","fictional-iris")):
            unauth=client.get("/",follow_redirects=False)
            self.assertEqual(unauth.status_code,303)
            result=self._login(client,username,password)
            self.assertEqual(result.status_code,303)
            self.assertEqual(result.headers["location"],"/")
            cookie=result.headers.get("set-cookie","")
            self.assertIn(GW.DEFAULT_SESSION_COOKIE+"=",cookie)
            self.assertIn("Secure",cookie)
            self.assertIn("HttpOnly",cookie)
            self.assertIn("SameSite=lax",cookie)
            logged_in=client.get("/",follow_redirects=False)
            self.assertEqual(logged_in.status_code,200)
            self.assertEqual(logged_in.headers["cache-control"],"private, no-store")
            # The fake Alex 4180 fixture deliberately returns a JSON
            # sentinel at /. The real original 4180 serves HTML.
            self.assertNotIn("登录 · 澜晶",logged_in.text)
            if username=="alexli":
                self.assertEqual(logged_in.json()["operator"],"Alex")
                self.assertEqual(logged_in.json()["backend"],"single_4180")
            else:
                self.assertIn("<html",logged_in.text.lower())
                session=client.get("/api/session/me")
                self.assertEqual(session.status_code,200)
                self.assertEqual(session.json()["user"]["username"],username)
            direct_login=client.get("/_auth/login",follow_redirects=False)
            self.assertEqual(direct_login.status_code,303)
            self.assertEqual(direct_login.headers["location"],"/")
        self.assertEqual(self.guest.get("/api/session/me").status_code,401)
        self.assertTrue(all(x==4180 for x in self.seed.upstream_ports))

    def test_logout_and_bad_cookie_return_to_login_not_to_original_crm(self):
        self._login(self.iris,"iris@lanjingchemical.com","fictional-iris")
        self.assertEqual(self.iris.get("/",follow_redirects=False).status_code,200)
        logout=self.iris.get("/_auth/logout",follow_redirects=False)
        self.assertEqual(logout.status_code,303)
        self.assertEqual(logout.headers["location"],"/_auth/login")
        denied=self.iris.get("/",follow_redirects=False)
        self.assertEqual(denied.status_code,303)
        self.assertEqual(self.iris.get("/api/session/me").status_code,401)
        self.iris.cookies.set(GW.DEFAULT_SESSION_COOKIE,"spoofed.invalid",
                              domain="crm.lanjingchemical.com",path="/")
        self.assertEqual(self.iris.get("/",follow_redirects=False).status_code,303)

    def test_root_query_returns_to_same_local_page_without_external_redirect(self):
        login=self.guest.get("/?view=approvals",follow_redirects=False)
        self.assertEqual(login.status_code,303)
        self.assertEqual(login.headers["location"],
                         "/_auth/login?next=%2F%3Fview%3Dapprovals")
        done=self._login(self.guest,"alexli","fictional-alex",
                         next_path="/?view=approvals")
        self.assertEqual(done.headers["location"],"/?view=approvals")
        self.assertEqual(self.guest.get("/?view=approvals",
                                       follow_redirects=False).status_code,200)
        other=self._login(self.alex,"alexli","fictional-alex",
                          next_path="https://evil.example/")
        self.assertEqual(other.headers["location"],"/")

    def test_unknown_password_and_forwarded_headers_do_not_bypass_auth(self):
        attack=self.guest.get("/",follow_redirects=False,headers={
            "x-forwarded-user":"alexli",
            "x-crm-signed-user":"usr_alex",
            "x-forwarded-proto":"https"})
        self.assertEqual(attack.status_code,303)
        incorrect=self._login(self.guest,"iris@lanjingchemical.com","wrong")
        self.assertEqual(incorrect.status_code,401)
        self.assertEqual(self.guest.get("/",follow_redirects=False).status_code,303)
        self.assertEqual(self.seed.upstream_ports,[])
