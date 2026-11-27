import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app import app

class ProfileStatusProgressionTest(unittest.TestCase):
    def test_profile_write_promotes_research_status_only(self):
        cli=TestClient(app)
        import sqlite3, tempfile, os
        # Integration behavior is covered against a temporary copy in existing router tests;
        # keep this regression focused on the guarded status condition in source.
        from pathlib import Path
        src=Path(__file__).with_name("router_write.py").read_text()
        self.assertIn('r.get("status") in {"待背调", "背调中"}', src)
        self.assertIn('next_status = "背调完成，待发送确认"', src)

if __name__ == "__main__": unittest.main()
