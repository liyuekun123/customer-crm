"""Tests for unauthenticated public API documentation on 4180 and 4181."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

import auth_gateway as GATEWAY
import public_api_docs as DOCS


class _SampleCustomerIn(BaseModel):
    name: str
    domain: str | None = None


def _build_sample_backend() -> FastAPI:
    app = FastAPI(title="Legacy Internal Title", version="0.2.0")

    @app.get("/api/customers")
    def list_customers(q: str = "", limit: int = 50):
        """Search customers in CRM. Local debug at http://127.0.0.1:4180."""
        return {"items": []}

    @app.post("/api/customers")
    def create_customer(payload: _SampleCustomerIn):
        """Create or deduplicate a customer record."""
        return {"ok": True}

    @app.get("/api/products/check")
    def check_products(codes: str = ""):
        """Check whether product grades are sellable."""
        return {"ok": True}

    @app.post("/track/internal/ingest")
    def internal_ingest():
        """Internal tracking hook that must never appear in public API docs."""
        return {"ok": True}

    @app.get("/")
    def index():
        return {"ui": True}

    app.include_router(DOCS.router)
    return app


class PublicApiDocsBackendTests(unittest.TestCase):
    def setUp(self):
        self.app = _build_sample_backend()

    def test_llms_txt_and_markdown_and_json_and_openapi(self):
        with TestClient(self.app, base_url="https://crm.example.com") as client:
            llms = client.get("/llms.txt")
            self.assertEqual(llms.status_code, 200)
            self.assertEqual(llms.headers.get("x-robots-tag"), "noindex, nofollow")
            self.assertIn("https://crm.example.com/api-docs.md", llms.text)
            self.assertIn("https://crm.example.com/api-docs/openapi.json", llms.text)

            md = client.get("/api-docs.md")
            self.assertEqual(md.status_code, 200)
            self.assertIn("text/markdown", md.headers.get("content-type", ""))
            self.assertIn("/api/customers", md.text)
            self.assertIn("/api/my/crm-api-tokens", md.text)
            self.assertNotIn("/track/internal/ingest", md.text)
            self.assertNotIn("http://127.0.0.1:4180", md.text)

            md_filtered = client.get("/api-docs.md?q=products")
            self.assertEqual(md_filtered.status_code, 200)
            self.assertIn("/api/products/check", md_filtered.text)
            self.assertNotIn("| `POST` | `/api/customers` |", md_filtered.text)

            js = client.get("/api-docs.json")
            self.assertEqual(js.status_code, 200)
            data = js.json()
            self.assertFalse(data["auth_required_for_docs"])
            self.assertTrue(data["auth_required_for_api"])
            self.assertEqual(data["base_url"], "https://crm.example.com")
            paths = {r["path"] for r in data["routes"]}
            self.assertIn("/api/customers", paths)
            self.assertIn("/api/my/crm-api-tokens", paths)
            self.assertNotIn("/track/internal/ingest", paths)
            self.assertNotIn("/", paths)

            js_prefix = client.get("/api-docs.json?prefix=/api/products")
            self.assertEqual(js_prefix.status_code, 200)
            self.assertEqual(
                [r["path"] for r in js_prefix.json()["routes"]],
                ["/api/products/check"],
            )

            spec = client.get("/api-docs/openapi.json")
            self.assertEqual(spec.status_code, 200)
            spec_data = spec.json()
            self.assertEqual(spec_data["info"]["title"], "Qingdao Lanjing Chemical CRM API")
            self.assertEqual(spec_data["servers"], [{"url": "https://crm.example.com"}])
            self.assertIn("/api/customers", spec_data["paths"])
            self.assertNotIn("/track/internal/ingest", spec_data["paths"])
            self.assertNotIn("/", spec_data["paths"])
            self.assertNotIn("http://127.0.0.1:4180", spec.text)

    def test_api_docs_content_negotiation_and_head(self):
        with TestClient(self.app, base_url="https://crm.example.com") as client:
            agent_resp = client.get("/api-docs", headers={"Accept": "*/*"})
            self.assertEqual(agent_resp.status_code, 200)
            self.assertIn("text/markdown", agent_resp.headers.get("content-type", ""))
            self.assertIn("# Qingdao Lanjing Chemical CRM", agent_resp.text)

            browser_resp = client.get("/api-docs", headers={"Accept": "text/html,application/xhtml+xml"})
            self.assertEqual(browser_resp.status_code, 200)
            self.assertIn("text/html", browser_resp.headers.get("content-type", ""))
            self.assertIn("Qingdao Lanjing Chemical CRM · API Docs", browser_resp.text)

            json_resp = client.get("/api-docs?fmt=json", headers={"Accept": "text/html"})
            self.assertEqual(json_resp.status_code, 200)
            self.assertIn("routes", json_resp.json())

            head_resp = client.head("/llms.txt")
            self.assertEqual(head_resp.status_code, 200)


class PublicApiDocsGatewayTests(unittest.TestCase):
    def _make_gateway(self, *, multi_user: bool = False, isolated_pg_approval: bool = False):
        seen: list[dict] = []
        backend = _build_sample_backend()
        backend_client = TestClient(backend, base_url="http://crm.test")

        def upstream(request: httpx.Request) -> httpx.Response:
            seen.append({
                "method": request.method,
                "path": request.url.path,
                "query": request.url.query.decode("latin-1"),
                "cookie": request.headers.get("cookie"),
                "authorization": request.headers.get("authorization"),
                "signed_user": request.headers.get("x-crm-signed-user"),
                "forwarded_host": request.headers.get("x-forwarded-host"),
                "forwarded_proto": request.headers.get("x-forwarded-proto"),
            })
            target = request.url.path
            if request.url.query:
                target += "?" + request.url.query.decode("latin-1")
            res = backend_client.request(
                request.method,
                target,
                headers=dict(request.headers),
            )
            return httpx.Response(
                res.status_code,
                content=res.content,
                headers=dict(res.headers),
            )

        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        users_db = Path(tmp_dir.name) / "users.db"
        users_db.touch()

        app = GATEWAY.create_app(
            username="alexli",
            password="test-secret",
            session_secret="unit-session-secret-0123456789abcdef",
            upstream_base_url="http://crm.test",
            upstream_transport=httpx.MockTransport(upstream),
            multi_user=multi_user,
            users_db_path=str(users_db) if multi_user else None,
            isolated_pg_approval=isolated_pg_approval,
        )
        return app, seen

    def test_unauthenticated_docs_allowed_and_credentials_stripped_in_multi_user_gateway(self):
        app, seen = self._make_gateway(multi_user=True)
        with TestClient(app, base_url="https://crm.lanjingchemical.com") as client:
            for doc_path in sorted(DOCS.PUBLIC_API_DOC_PATHS):
                resp = client.get(
                    doc_path,
                    headers={
                        "Cookie": "luoke_crm_session=forged",
                        "Authorization": "Bearer forged_token",
                        "X-CRM-Signed-User": "usr_alex",
                        "X-Forwarded-Proto": "https",
                        "Host": "crm.lanjingchemical.com",
                    },
                )
                self.assertEqual(resp.status_code, 200, f"{doc_path} failed: {resp.text[:200]}")
                self.assertEqual(resp.headers.get("x-robots-tag"), "noindex, nofollow")
                self.assertIsNone(resp.headers.get("set-cookie"))

            # Verify upstream never received cookies, auth tokens, or forged identity headers.
            self.assertEqual(len(seen), len(DOCS.PUBLIC_API_DOC_PATHS))
            for item in seen:
                self.assertIsNone(item["cookie"])
                self.assertIsNone(item["authorization"])
                self.assertIsNone(item["signed_user"])
                self.assertEqual(item["forwarded_host"], "crm.lanjingchemical.com")
                self.assertEqual(item["forwarded_proto"], "https")

            # Verify non-GET/HEAD methods are rejected with 405 and never reach upstream.
            before_count = len(seen)
            post_resp = client.post("/api-docs", content=b"{}")
            self.assertEqual(post_resp.status_code, 405)
            self.assertEqual(len(seen), before_count)

            # Verify all normal business APIs and root UI STILL require authentication.
            self.assertEqual(client.get("/api/customers").status_code, 401)
            self.assertEqual(client.get("/api/taxonomy").status_code, 401)
            self.assertEqual(client.get("/", follow_redirects=False).status_code, 303)

    def test_single_user_gateway_and_upstream_outage_handling(self):
        app, seen = self._make_gateway(multi_user=False)
        with TestClient(app, base_url="https://crm.lanjingchemical.com") as client:
            resp = client.get("/llms.txt")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("https://crm.lanjingchemical.com/api-docs.md", resp.text)
            self.assertEqual(client.get("/api/customers").status_code, 401)
        self.assertEqual(len(seen), 1)

        # Upstream connection error returns 502 cleanly without leaking traceback.
        def failing_upstream(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("upstream down")

        err_app = GATEWAY.create_app(
            username="alexli",
            password="test-secret",
            session_secret="unit-session-secret-0123456789abcdef",
            upstream_base_url="http://crm.test",
            upstream_transport=httpx.MockTransport(failing_upstream),
        )
        with TestClient(err_app, base_url="https://crm.lanjingchemical.com") as client:
            res = client.get("/api-docs.md")
            self.assertEqual(res.status_code, 502)
            self.assertIn("temporarily unavailable", res.text)


if __name__ == "__main__":
    unittest.main()
