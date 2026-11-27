"""M750 opt-in endpoint: local-only, no send, no cutover."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
import multi_sales_m750_readonly_runtime_endpoint as M

class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m750_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        for name in M.FILES:
            (self.root/name).write_text("# fictional "+name+"\n")
        self.flag=patch.dict(os.environ,{"LANJING_M750_RUNTIME_READONLY":"1"})
        self.flag.start();self.addCleanup(self.flag.stop)
        self.e=M.ReadonlyRuntimeEvidence(root=self.root,mailbox="alex@example.test")
        self.app=Starlette(routes=[Route("/runtime/evidence",self.e.endpoint)])
        self.client=TestClient(self.app,client=("127.0.0.1",12345))
        self.url="/runtime/evidence?challenge="+"A"*32
    def test_valid_loopback_observation_never_permits_cutover(self):
        r=self.client.get(self.url)
        self.assertEqual(r.status_code,200)
        j=r.json()
        self.assertTrue(j["source_files_unchanged"])
        self.assertEqual(j["pid"],os.getpid())
        self.assertFalse(j["signed_process_identity"])
        self.assertFalse(j["loaded_bytecode_attested"])
        self.assertFalse(j["can_send"])
        self.assertFalse(j["can_stop_4192"])
    def test_disabled_not_exposed(self):
        self.e.enabled=False
        self.assertEqual(self.client.get(self.url).status_code,404)
    def test_missing_challenge_denied(self):
        self.assertEqual(self.client.get("/runtime/evidence").status_code,400)
    def test_invalid_challenge_denied(self):
        self.assertEqual(self.client.get("/runtime/evidence?challenge=bad").status_code,400)
    def test_file_modified_after_start_detected(self):
        (self.root/"scheduler.py").write_text("# changed\n")
        self.assertFalse(self.client.get(self.url).json()["source_files_unchanged"])
    def test_missing_file_detected(self):
        (self.root/"mailsmtp.py").unlink()
        self.assertFalse(self.client.get(self.url).json()["source_files_unchanged"])
    def test_symlink_detected(self):
        (self.root/"mailsmtp.py").unlink()
        (self.root/"mailsmtp.py").symlink_to(self.root/"scheduler.py")
        self.assertFalse(self.client.get(self.url).json()["source_files_unchanged"])
    def test_loopback_restriction(self):
        from types import SimpleNamespace
        from starlette.requests import Request
        import asyncio
        async def check():
            scope={"type":"http","method":"GET","scheme":"http",
                   "path":"/runtime/evidence","query_string":b"challenge="+b"A"*32,
                   "headers":[],"client":("203.0.113.2",1234),
                   "server":("127.0.0.1",8080),"http_version":"1.1"}
            return await self.e.endpoint(Request(scope))
        self.assertEqual(asyncio.run(check()).status_code,404)
if __name__=="__main__":unittest.main()
