import unittest

import httpx
from fastapi.testclient import TestClient

from lan_gateway import create_app, permitted_peer


class LanGatewayTests(unittest.TestCase):
    def test_private_subnet_peer_guard(self):
        self.assertTrue(permitted_peer("192.168.31.27", "192.168.31.0/24"))
        self.assertFalse(permitted_peer("192.168.32.27", "192.168.31.0/24"))
        self.assertFalse(permitted_peer("100.100.31.10", "192.168.31.0/24"))
        self.assertFalse(permitted_peer("8.8.8.8", "192.168.31.0/24"))

    def test_disallow_public_or_large_ranges(self):
        with self.assertRaises(RuntimeError):
            create_app(lan_cidr="0.0.0.0/0")
        with self.assertRaises(RuntimeError):
            create_app(lan_cidr="192.168.0.0/16")

    def test_lan_can_open_crm_and_upload_without_login(self):
        intercepted = []
        def upstream(req: httpx.Request):
            intercepted.append(req)
            return httpx.Response(200, content=b"ok", headers={"Content-Type":"text/plain"})
        app = create_app(lan_cidr="192.168.31.0/24",
                         transport=httpx.MockTransport(upstream))
        with TestClient(app, client=("192.168.31.44",55335)) as c:
            response = c.get("/api/runtime-control?foo=1")
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.text,"ok")
            response = c.post("/api/email-attachments/upload",content=b"%PDF-1.4",
                              headers={"Content-Type":"application/octet-stream",
                                       "X-Filename":"document.pdf"})
            self.assertEqual(response.status_code,200)
        self.assertEqual(len(intercepted),2)
        self.assertEqual(intercepted[0].url.path,"/api/runtime-control")
        self.assertEqual(intercepted[0].url.query,b"foo=1")
        self.assertEqual(intercepted[0].headers["x-forwarded-for"],"192.168.31.44")
        self.assertEqual(intercepted[1].content,b"%PDF-1.4")

    def test_lan_history_read_only_gate_keeps_loopback_identity_without_login(self):
        from lan_gateway import is_read_only_historical_route
        self.assertTrue(is_read_only_historical_route(
            "GET", "/api/lanjing/accounts/CUS-0214/historical-context"))
        self.assertTrue(is_read_only_historical_route(
            "GET", "/api/lanjing/accounts/CUS-0214/luoke-archive"))
        for method,path in [
            ("POST","/api/lanjing/accounts/CUS-0214/luoke-archive"),
            ("GET","/api/shared-knowledge/customer/CUS-0212"),
            ("GET","/api/lanjing/accounts/CUS-0214/first-touch-preview"),
            ("GET","/api/lanjing/accounts/not-an-id/luoke-archive"),
        ]:
            self.assertFalse(is_read_only_historical_route(method,path))

        seen=[]
        def upstream(req):
            seen.append((req.url.path,req.method,req.headers.get("x-forwarded-for")))
            return httpx.Response(200,text="fixture only")
        app=create_app(lan_cidr="192.168.31.0/24",
                       transport=httpx.MockTransport(upstream))
        with TestClient(app,client=("192.168.31.44",55335)) as c:
            for p in ["/api/lanjing/accounts/CUS-0214/historical-context",
                      "/api/lanjing/accounts/CUS-0214/luoke-archive"]:
                self.assertEqual(c.get(p).status_code,200)
            self.assertEqual(c.get("/api/shared-knowledge/customer/CUS-0212").status_code,200)
            self.assertEqual(c.post("/api/lanjing/accounts/CUS-0214/luoke-archive").status_code,200)
        self.assertEqual([x[2] for x in seen],
                         [None,None,"192.168.31.44","192.168.31.44"])
        # The private-subnet boundary remains enforced for history too.
        with TestClient(app,client=("10.0.0.19",5113)) as remote:
            self.assertEqual(remote.get(
                "/api/lanjing/accounts/CUS-0214/luoke-archive").status_code,403)

    def test_non_lan_denied(self):
        app=create_app(lan_cidr="192.168.31.0/24",
                       transport=httpx.MockTransport(lambda _: httpx.Response(200)))
        with TestClient(app, client=("10.1.5.3",5555)) as c:
            response=c.get("/api/customers")
        self.assertEqual(response.status_code,403)


if __name__=="__main__":
    unittest.main()
