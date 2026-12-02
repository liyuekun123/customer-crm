"""Isolated tests for local_chrome_cdp and its integration with procurement & research evidence."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import unittest
from unittest.mock import Mock, patch

os.environ["CRM_TEST_MODE"] = "1"

import antigravity_crm_route as ROUTE
import antigravity_research_evidence as EVIDENCE
import lanjing_procurement_contact_research_service as PROC
import local_chrome_cdp as CDP
import prospect_website_research as PWR


class LocalChromeCdpTests(unittest.TestCase):
    def setUp(self):
        with CDP._PROBE_CACHE_LOCK:
            CDP._PROBE_CACHE.clear()

    def test_disabled_by_default_in_test_mode_and_ssrf_guards(self):
        self.assertFalse(CDP.is_available())
        for bad in (
            "http://example.com/",
            "https://127.0.0.1/",
            "https://192.168.1.10/admin",
            "https://www.linkedin.com/login",
            "https://www.linkedin.com/in/alice?token=secret123",
            "https://internal.local/page",
        ):
            with self.assertRaises(ValueError):
                CDP._validate_target_url(bad)

    def test_block_detection_fails_closed_on_authwall_and_captcha(self):
        self.assertEqual(
            CDP._detect_block_reason("https://www.linkedin.com/authwall?trk=abc", "LinkedIn", "Authwall"),
            "auth_wall_redirect",
        )
        self.assertEqual(
            CDP._detect_block_reason("https://www.linkedin.com/in/alice/", "Sign In | LinkedIn", "Sign in"),
            "login_or_challenge_title",
        )
        self.assertEqual(
            CDP._detect_block_reason("https://www.tofler.in/company/x", "Just a moment...", "Verify you are human"),
            "login_or_challenge_title",
        )
        self.assertIsNone(
            CDP._detect_block_reason(
                "https://www.linkedin.com/in/alice/",
                "Alice Chen - Procurement Manager | LinkedIn",
                "Alice Chen Procurement Manager at Polymer Co " + ("experience " * 30),
            )
        )

    def test_end_to_end_cdp_loopback_session_and_fallback_integration(self):
        import websockets

        ws_port_holder: dict[str, int] = {}
        closed_targets: list[str] = []

        async def ws_handler(ws):
            async for raw in ws:
                req = json.loads(raw)
                mid = req.get("id")
                method = req.get("method")
                if method == "Target.createTarget":
                    await ws.send(json.dumps({"id": mid, "result": {"targetId": "T-1"}}))
                elif method == "Target.attachToTarget":
                    await ws.send(json.dumps({"id": mid, "result": {"sessionId": "S-1"}}))
                elif method == "Target.closeTarget":
                    closed_targets.append((req.get("params") or {}).get("targetId"))
                    await ws.send(json.dumps({"id": mid, "result": {"success": True}}))
                elif method == "Page.enable":
                    await ws.send(json.dumps({"id": mid, "sessionId": "S-1", "result": {}}))
                elif method == "Page.navigate":
                    await ws.send(json.dumps({"id": mid, "sessionId": "S-1", "result": {"frameId": "F-1"}}))
                elif method == "Runtime.evaluate":
                    await ws.send(
                        json.dumps(
                            {
                                "id": mid,
                                "sessionId": "S-1",
                                "result": {
                                    "result": {
                                        "value": {
                                            "url": "https://www.linkedin.com/in/umutcan-ozkan/",
                                            "title": "Umutcan Ozkan - Purchasing | LinkedIn",
                                            "ready": "complete",
                                            "text": "Eurotec Engineering Plastics\nUmutcan Ozkan\nHead of Raw Material Purchasing\n"
                                            + ("Polymer compounding raw material sourcing " * 10),
                                        }
                                    }
                                },
                            }
                        )
                    )

        ws_ready = threading.Event()
        ws_stop: list[asyncio.AbstractEventLoop] = []

        def run_ws():
            async def runner():
                async with websockets.serve(ws_handler, "127.0.0.1", 0) as server:
                    ws_port_holder["port"] = server.sockets[0].getsockname()[1]
                    ws_stop.append(asyncio.get_running_loop())
                    ws_ready.set()
                    await asyncio.Future()

            try:
                asyncio.run(runner())
            except asyncio.CancelledError:
                pass

        t = threading.Thread(target=run_ws, daemon=True)
        t.start()
        ws_ready.wait(timeout=5)
        ws_port = ws_port_holder["port"]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/json/version":
                    body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}/devtools/browser/1"}).encode()
                elif self.path == "/json/list":
                    body = json.dumps([{"id": "T-1", "type": "page", "webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}/devtools/page/1"}]).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)
        if ws_stop:
            loop = ws_stop[0]
            self.addCleanup(lambda: loop.call_soon_threadsafe(lambda: [task.cancel() for task in asyncio.all_tasks(loop)]))

        cdp_base = f"http://127.0.0.1:{httpd.server_address[1]}"
        with patch.dict(
            os.environ,
            {
                "CRM_CHROME_CDP_TEST_ALLOW": "1",
                "CRM_CHROME_CDP_URL": cdp_base,
            },
        ), patch.object(PWR, "_assert_safe_browser_dns", return_value=None):
            self.assertTrue(CDP.is_available())
            page = CDP.fetch_page_text("https://www.linkedin.com/in/umutcan-ozkan/")
            self.assertEqual(page["transport"], "local_chrome_cdp")
            self.assertIn("Umutcan Ozkan", page["text"])
            self.assertEqual(closed_targets, ["T-1"])

            # Verify PublicSourceReader uses CDP for LinkedIn directly when authorized
            net = Mock()
            reader = EVIDENCE.PublicSourceReader({"www.linkedin.com"}, max_reads=1, network=net)
            orig = reader.read("https://www.linkedin.com/in/umutcan-ozkan/")
            self.assertIn("Head of Raw Material Purchasing", orig.excerpt)
            net.fetch.assert_not_called()

            # Verify procurement _safe_fetch uses CDP for LinkedIn directly without failing
            text = PROC._safe_fetch("https://www.linkedin.com/in/umutcan-ozkan/", company_name="Eurotec Engineering Plastics")
            self.assertIn("Head of Raw Material Purchasing", text)

            # Verify build_scope adds RESEARCH_CDP_HOSTS for discover_procurement_contacts_v1 when CDP is live
            scope = ROUTE.build_scope(
                "discover_procurement_contacts_v1",
                {"public_company": {"name": "Eurotec Engineering Plastics", "domain": "eurotec-ep.com"}, "original_source_leads": []},
            )
            self.assertIn("www.linkedin.com", scope["allowed_hosts"])
            self.assertIn("www.tofler.in", scope["allowed_hosts"])

    def test_devtools_active_port_file_discovery(self):
        import socket, tempfile
        from pathlib import Path

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        port = sock.getsockname()[1]

        with tempfile.TemporaryDirectory() as td:
            port_file = Path(td) / "DevToolsActivePort"
            port_file.write_text(f"{port}\n/devtools/browser/abc-123\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"CRM_CHROME_CDP_TEST_ALLOW": "1", "CRM_CHROME_DEVTOOLS_PORT_FILE": str(port_file)},
            ):
                os.environ.pop("CRM_CHROME_CDP_URL", None)
                ep = CDP.resolve_endpoint()
                self.assertEqual(ep, ("DevToolsActivePort", f"ws://127.0.0.1:{port}/devtools/browser/abc-123"))


if __name__ == "__main__":
    unittest.main()
