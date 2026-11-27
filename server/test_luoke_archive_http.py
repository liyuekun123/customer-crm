"""Live app archive API gate tests without any production mutation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import app as LIVE
import legacy_archive_guard as ARCH


class ArchiveWebGateTests(unittest.TestCase):
    def test_legacy_mutations_blocked_but_read_only_status_available(self):
        with tempfile.TemporaryDirectory(prefix="luoke-archive-webtest-") as tmp:
            root = Path(tmp)
            old_db = root / "legacy.db"
            lock = root / "frozen.json"
            lock.write_text("frozen", encoding="utf8")
            with patch.object(ARCH, "LOCK_PATH", lock), \
                 patch.object(ARCH, "PRODUCTION_DB", old_db.resolve()), \
                 patch.object(LIVE, "DB_PATH", str(old_db)):
                # TestClient without context manager skips startup/real worker spawn.
                client = TestClient(LIVE.app)
                for method, url in (
                    ("POST", "/api/runtime-control"),
                    ("POST", "/api/email-outbox/EMAIL-FAKE/send-now"),
                    ("POST", "/api/whatsapp-outbox/WA-FAKE/schedule"),
                    ("PATCH", "/api/email-outbox/EMAIL-FAKE"),
                    ("DELETE", "/api/email-outbox/EMAIL-FAKE"),
                ):
                    response = client.request(method, url, json={})
                    self.assertEqual(response.status_code, 423, (method,url,response.text[:100]))
                    self.assertTrue(response.json()["read_only"])
                status = client.get("/api/runtime-control")
                self.assertEqual(status.status_code, 200)
                self.assertTrue(status.json()["archive"]["frozen"])


if __name__ == "__main__":
    unittest.main()
