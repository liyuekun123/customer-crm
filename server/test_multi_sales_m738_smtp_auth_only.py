"""M738 strict zero-send SMTP AUTH tests using fake example.test mailboxes."""
from __future__ import annotations

import socket
import smtplib
import ssl
import json
import urllib.error
import unittest
from dataclasses import replace
from unittest.mock import patch

import multi_sales_smtp_auth_only_m738 as AUTH
from test_multi_sales_m736_smtp_settings import (
    EncryptedSettingsFixture,SignedWebEncryptedSMTPTests)


class FakeSMTP:
    def __init__(self,mode,ip,host,port,context,events,
                 *,has_tls=True,has_auth=True,fail_auth=False):
        self.mode=mode
        self.events=events
        self.has_tls=has_tls
        self.has_auth=has_auth
        self.fail_auth=fail_auth
        self.secure=mode=="ssl_tls"
        self.events.append(("connect",mode,ip,host,port))

    def ehlo(self):
        self.events.append(("ehlo",self.secure))
        return 250,b"synthetic hello"

    def has_extn(self,feature):
        self.events.append(("feature",feature,self.secure))
        return {"starttls":self.has_tls,"auth":self.has_auth}[feature]

    def starttls(self,*,context):
        self.events.append(("starttls",not self.secure))
        self.secure=True

    def login(self,user,password):
        assert self.secure,"SMTP AUTH before TLS is forbidden"
        self.events.append(("login",user,password))
        if self.fail_auth:
            raise smtplib.SMTPAuthenticationError(535,b"fake bad login")

    def quit(self):
        self.events.append(("quit",))

    # Deliberately no MAIL FROM / RCPT TO / DATA / sendmail interface.


class SMTPAuthOnlyTransportTests(EncryptedSettingsFixture):
    def setUp(self):
        super().setUp()
        # The production throttle is intentionally in-process and persists
        # across requests. Reset only for isolated synthetic test fixtures.
        with AUTH._guard:
            AUTH._attempts.clear()
            AUTH._active.clear()
        self.events=[]
        self._ip="93.184.215.14"
        self.resolver=lambda host,port,*,type: [
            (socket.AF_INET,socket.SOCK_STREAM,6,"",
             (self._ip,port))]
        self.opts={}
        self.factory=lambda mode,ip,host,port,context:FakeSMTP(
            mode,ip,host,port,context,self.events,**self.opts)

    def verify(self,spec,*,now=1000):
        return AUTH.verify_for_owner(
            self.fx.db,self.fx.root,
            spec.owner_user_id,spec.account_id,
            resolver=self.resolver,factory=self.factory,now=now)

    def test_ssl465_auth_only_with_strict_owner_and_no_mail(self):
        spec=self.fx.spec(0)
        self.save(spec)
        result=self.verify(spec)
        self.assertTrue(result["smtp_login_accepted"])
        self.assertTrue(result["tls_verified"])
        self.assertEqual(result["smtp_messages_sent"],0)
        self.assertFalse(result["can_send"])
        self.assertEqual([e[0] for e in self.events],
                         ["connect","ehlo","feature","login","quit"])
        self.assertEqual(self.events[0][1:3],
                         ("ssl_tls","93.184.215.14"))
        self.assertEqual(self.events[3][1],spec.sender)

    def test_starttls587_performs_tls_before_auth(self):
        spec=self.fx.spec(1)
        self.save(spec,security="starttls",port=587)
        self.assertTrue(self.verify(spec)["tls_verified"])
        self.assertEqual([e[0] for e in self.events],
                         ["connect","ehlo","feature","starttls",
                          "ehlo","feature","login","quit"])
        self.assertFalse(self.events[1][1])
        self.assertTrue(self.events[4][1])
        self.assertEqual(self.events[6][1],spec.sender)

    def test_starttls_unavailable_refuses_before_secret_transmission(self):
        spec=self.fx.spec(0)
        self.save(spec,security="starttls",port=587)
        self.opts["has_tls"]=False
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                    "tls_not_supported"):
            self.verify(spec)
        self.assertNotIn("login",[e[0] for e in self.events])
        self.assertIn(("quit",),self.events)

    def test_no_auth_extension_refuses_even_with_tls(self):
        spec=self.fx.spec(0)
        self.save(spec)
        self.opts["has_auth"]=False
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                    "smtp_auth_not_supported"):
            self.verify(spec)
        self.assertNotIn("login",[e[0] for e in self.events])

    def test_tls_certificate_error_refuses_without_login(self):
        spec=self.fx.spec(0)
        self.save(spec)
        def invalid_certificate(*args):
            raise ssl.SSLCertVerificationError("synthetic certificate mismatch")
        self.factory=invalid_certificate
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                    "tls_certificate_invalid"):
            self.verify(spec)
        self.assertNotIn("login",[e[0] for e in self.events])

    def test_connect_timeout_refuses_without_login(self):
        spec=self.fx.spec(0)
        self.save(spec)
        self.factory=lambda *args: (_ for _ in ()).throw(
            socket.timeout("synthetic test timeout"))
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                    "connection_timed_out"):
            self.verify(spec)
        self.assertEqual(self.events,[])

    def test_rejected_password_is_generic_safe_code(self):
        spec=self.fx.spec(0)
        self.save(spec)
        self.opts["fail_auth"]=True
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                    "authentication_rejected"):
            self.verify(spec)
        self.assertIn(("quit",),self.events)

    def test_private_or_mixed_dns_is_refused_before_connect(self):
        spec=self.fx.spec(0)
        self.save(spec)
        for i,ip in enumerate(("127.0.0.1","10.2.3.4","169.254.2.2",
                               "192.168.1.2","::1","fc00::1")):
            with self.subTest(ip=ip):
                self._ip=ip
                with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                            "host_not_public"):
                    self.verify(spec,now=1000+i*AUTH.WINDOW_SECONDS+1)
                self.assertEqual(self.events,[])

    def test_dns_rebinding_mix_rejected_and_no_second_hostname_lookup(self):
        lookups=[]
        def mixed(host,port,*,type):
            lookups.append((host,port))
            return [
                (socket.AF_INET,socket.SOCK_STREAM,6,"",("93.184.215.14",port)),
                (socket.AF_INET,socket.SOCK_STREAM,6,"",("127.0.0.1",port)),
            ]
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,"host_not_public"):
            AUTH._resolve_pinned_global_ip("smtp.example.test",465,
                                           resolver=mixed)
        self.assertEqual(len(lookups),1)

    def test_proxy_fake_ip_uses_safe_doh_for_auth_only_on_465(self):
        spec=self.fx.spec(0)
        self.save(spec)
        self._ip="198.18.0.39"
        doh_calls=[]
        fallback=lambda host:(
            doh_calls.append(host) or ["172.65.255.143"])
        self.assertTrue(AUTH.verify_for_owner(
            self.fx.db,self.fx.root,spec.owner_user_id,spec.account_id,
            resolver=self.resolver,factory=self.factory,now=1000,
            doh_resolver=fallback)["tls_verified"])
        self.assertEqual(doh_calls,["smtp.hostinger.com"])
        self.assertEqual(self.events[0][2],"172.65.255.143")
        self.assertEqual(self.events[0][3],"smtp.hostinger.com")
        self.assertEqual(self.events[3][0],"login")
        self.assertNotIn("sendmail",[e[0] for e in self.events])

    def test_proxy_fake_ip_starttls_587_auth_only(self):
        spec=self.fx.spec(0)
        self.save(spec,security="starttls",port=587)
        self._ip="198.18.0.45"
        self.assertTrue(AUTH.verify_for_owner(
            self.fx.db,self.fx.root,spec.owner_user_id,spec.account_id,
            resolver=self.resolver,factory=self.factory,now=1000,
            doh_resolver=lambda host:["172.65.255.143"])["ok"])
        self.assertEqual(self.events[0][2],"172.65.255.143")
        self.assertEqual(self.events[3][0],"starttls")
        self.assertEqual(self.events[6][0],"login")

    def test_non_fake_private_address_never_uses_doh_fallback(self):
        spec=self.fx.spec(0)
        self.save(spec)
        for index,ip in enumerate(("192.168.1.2","127.0.0.1",
                                  "169.254.1.8","10.2.3.4")):
            self._ip=ip
            with self.subTest(ip=ip):
                with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                            "host_not_public"):
                    AUTH.verify_for_owner(
                        self.fx.db,self.fx.root,
                        spec.owner_user_id,spec.account_id,
                        resolver=self.resolver,factory=self.factory,
                        now=1000+index*AUTH.WINDOW_SECONDS,
                        doh_resolver=lambda host:self.fail(
                            "Private DNS must not trigger DoH bypass"))
        self.assertEqual(self.events,[])

    def test_mixed_real_and_fake_ip_does_not_use_doh(self):
        mixed=lambda host,port,*,type:[
            (socket.AF_INET,socket.SOCK_STREAM,6,"",("198.18.0.39",port)),
            (socket.AF_INET,socket.SOCK_STREAM,6,"",("172.65.255.143",port)),
        ]
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,"host_not_public"):
            AUTH._resolve_pinned_global_ip(
                "smtp.example.test",465,resolver=mixed,
                doh_resolver=lambda host:self.fail(
                    "Mixed system DNS must be rejected"))

    def test_fake_ip_with_doh_private_address_must_fail(self):
        self._ip="198.18.0.39"
        for record in (
            ["10.1.1.1"],["172.65.255.143","10.1.1.1"],
            ["198.18.0.40"],[],["not-an-ip"],
        ):
            with self.subTest(record=record):
                with self.assertRaises(AUTH.SMTPAuthRefused):
                    AUTH._resolve_pinned_global_ip(
                        "smtp.example.test",465,resolver=self.resolver,
                        doh_resolver=lambda host:record)

    def test_global_system_dns_skips_doh_entirely(self):
        self._ip="172.65.255.143"
        self.assertEqual(
            AUTH._resolve_pinned_global_ip(
                "smtp.example.test",465,resolver=self.resolver,
                doh_resolver=lambda host:self.fail(
                    "Public system DNS must not call DoH")),
            "172.65.255.143")

    def test_doh_response_accepts_only_original_or_cname_chain(self):
        class Response:
            status=200
            def __init__(self,body):
                self.body=json.dumps(body).encode()
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self,max_bytes):return self.body[:max_bytes]
        class Opener:
            def __init__(self,body):self.body=body
            def open(self,request,timeout):
                self_outer.assertEqual(request.full_url.split("?")[0],
                                       AUTH.DOH_PROVIDERS[0])
                self_outer.assertLessEqual(timeout,6)
                return Response(self.body)
        self_outer=self
        success={"Status":0,"Answer":[
            {"name":"smtp.example.test.","type":5,
             "data":"edge.example.test."},
            {"name":"edge.example.test.","type":1,
             "data":"172.65.255.143"},
            {"name":"wrong.example.test.","type":1,
             "data":"8.8.8.8"},
        ]}
        with patch.object(AUTH.urllib.request,"build_opener",
                          return_value=Opener(success)):
            self.assertEqual(AUTH._https_doh_a_lookup(
                "smtp.example.test"),["172.65.255.143"])

    def test_doh_unrelated_records_and_bad_status_fail_closed(self):
        class Response:
            status=200
            def __init__(self,body):self.body=json.dumps(body).encode()
            def __enter__(self):return self
            def __exit__(self,*args):return False
            def read(self,max_bytes):return self.body[:max_bytes]
        class Opener:
            def __init__(self,body):self.body=body
            def open(self,req,timeout):return Response(self.body)
        for body in (
            {"Status":3,"Answer":[]},
            {"Status":0,"Answer":[
                {"name":"evil.example.test.","type":1,
                 "data":"8.8.8.8"}]},
            {"Status":0,"Answer":[]},
        ):
            with patch.object(AUTH.urllib.request,"build_opener",
                              return_value=Opener(body)):
                with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                            "secure_dns_unavailable"):
                    AUTH._https_doh_a_lookup("smtp.example.test")

    def test_doh_http_redirect_is_not_followed(self):
        no_redirect=AUTH._NoRedirect()
        with self.assertRaises(urllib.error.HTTPError):
            no_redirect.redirect_request(
                type("R",(),{"full_url":AUTH.DOH_PROVIDERS[0]})(),
                None,302,"Moved",{},"http://127.0.0.1/private")

    def test_throttle_3_per_10minutes_and_active_conflict(self):
        spec=self.fx.spec(0)
        self.save(spec)
        with AUTH._guard:
            AUTH._attempts.pop(spec.slot,None)
            AUTH._active.discard(spec.slot)
        for when in (1000,1001,1002):
            self.verify(spec,now=when)
        with self.assertRaisesRegex(AUTH.SMTPAuthRefused,"rate_limited"):
            self.verify(spec,now=1003)
        self.verify(spec,now=1700)
        with AUTH._guard:
            AUTH._active.add(spec.slot)
        try:
            with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                        "already_running"):
                self.verify(spec,now=1701)
        finally:
            with AUTH._guard:AUTH._active.discard(spec.slot)

    def test_account_owner_injection_does_not_touch_secret(self):
        spec=self.fx.spec(0)
        self.save(spec)
        with self.assertRaises(Exception):
            AUTH.verify_for_owner(
                self.fx.db,self.fx.root,self.fx.accounts[1][0],
                spec.account_id,resolver=self.resolver,factory=self.factory,
                now=1000)
        self.assertEqual(self.events,[])

    def test_synthetic_hooks_cannot_be_used_for_real_mailbox(self):
        spec=self.fx.spec(0)
        with patch.object(AUTH.SETTINGS,"resolve_owner_spec",
                          return_value=replace(
                              spec,sender="alex@lanjingchemical.com")):
            with self.assertRaisesRegex(AUTH.SMTPAuthRefused,
                                        "synthetic_test_hooks_refused"):
                AUTH.verify_for_owner(self.fx.db,self.fx.root,
                    spec.owner_user_id,spec.account_id,
                    resolver=self.resolver,factory=self.factory,now=1000)


class SignedSMTPAuthEndpointTests(SignedWebEncryptedSMTPTests):
    def test_no_login_with_unsigned_session(self):
        self.browser.cookies.clear()
        result=self.browser.post(
            "/api/my/employee-mailbox/smtp-settings/verify-auth",
            headers={"Origin":"http://localhost",
                     "X-Mailbox-Admin-Csrf":"made-up"},
            json={"confirm":"smtp_auth_only"})
        self.assertEqual(result.status_code,403)

    def test_owner_explicit_button_can_login_with_fake_transport_only(self):
        for actor,account in self.fx.accounts:
            self.sign_in(actor)
            spec=self.specs[account]
            self.submit(self.payload(spec))
            csrf=self.state().json()["csrf"]
            events=[]
            resolver=lambda host,port,*,type: [
                (socket.AF_INET,socket.SOCK_STREAM,6,"",
                 ("93.184.215.14",port))]
            factory=lambda mode,ip,host,port,ctx:FakeSMTP(
                mode,ip,host,port,ctx,events)
            real_verify=AUTH.verify_for_owner
            def isolated(db,root,owner,aid):
                return real_verify(
                    db,root,owner,aid,resolver=resolver,factory=factory,
                    now=1000)
            with patch.object(AUTH,"verify_for_owner",side_effect=isolated):
                response=self.browser.post(
                    "/api/my/employee-mailbox/smtp-settings/verify-auth",
                    headers={"Origin":"http://localhost",
                             "X-Mailbox-Admin-Csrf":csrf},
                    json={"confirm":"smtp_auth_only"})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()["mailbox"],spec.sender)
            self.assertEqual(response.json()["smtp_messages_sent"],0)
            self.assertFalse(response.json()["can_send"])
            self.assertIn(("quit",),events)

    def test_missing_confirmation_fails_before_any_auth(self):
        token=self.state().json()["csrf"]
        with patch.object(AUTH,"verify_for_owner") as mock_auth:
            response=self.browser.post(
                "/api/my/employee-mailbox/smtp-settings/verify-auth",
                headers={"Origin":"http://localhost",
                         "X-Mailbox-Admin-Csrf":token},
                json={"confirm":"send_test_email"})
        self.assertEqual(response.status_code,400)
        mock_auth.assert_not_called()

    def test_external_origin_refused(self):
        token=self.state().json()["csrf"]
        with patch.object(AUTH,"verify_for_owner") as mock_auth:
            response=self.browser.post(
                "/api/my/employee-mailbox/smtp-settings/verify-auth",
                headers={"Origin":"https://evil.example.test",
                         "X-Mailbox-Admin-Csrf":token},
                json={"confirm":"smtp_auth_only"})
        self.assertEqual(response.status_code,403)
        mock_auth.assert_not_called()

    def test_auth_error_does_not_leak_password_or_raw_server_error(self):
        spec=self.fx.spec(0)
        self.submit(self.payload(spec))
        token=self.state().json()["csrf"]
        with patch.object(AUTH,"verify_for_owner",
                          side_effect=AUTH.SMTPAuthRefused(
                              "authentication_rejected")):
            result=self.browser.post(
                "/api/my/employee-mailbox/smtp-settings/verify-auth",
                headers={"Origin":"http://localhost",
                         "X-Mailbox-Admin-Csrf":token},
                json={"confirm":"smtp_auth_only"})
        self.assertEqual(result.status_code,409)
        self.assertIn("拒绝登录",result.json()["detail"])
        self.assertNotIn("SYNTHETIC-NOT-A-REAL-PASSWORD",result.text)


if __name__=="__main__":
    unittest.main()
