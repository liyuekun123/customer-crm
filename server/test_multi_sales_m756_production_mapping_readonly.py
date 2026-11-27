"""M756 aggregate read-only mapping tests, temporary SQLite only."""
import sys
from pathlib import Path
import sqlite3
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m756_audit_production_mapping_readonly as M
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m756_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.crm=Path(self.tmp.name)/"crm.sqlite"
        self.legacy=Path(self.tmp.name)/"legacy.sqlite"
        for path,table,columns in ((self.crm,"email_outbox",M.REQUIRED_CRM),
                                   (self.legacy,"outbox",M.REQUIRED_LEGACY)):
            with sqlite3.connect(path) as c:
                c.execute("CREATE TABLE "+table+" ("+
                          ",".join(x+" TEXT" for x in columns)+")")
    def test_empty_fixture_always_blocks_cutover(self):
        r=M.audit(self.crm,self.legacy)
        self.assertEqual(r["crm_rows"],0)
        self.assertFalse(r["can_send"])
        self.assertFalse(r["production_switch_ready"])
    def test_missing_column_blocks(self):
        with sqlite3.connect(self.crm) as c:
            c.execute("DROP TABLE email_outbox")
            c.execute("CREATE TABLE email_outbox (id TEXT)")
        self.assertIn("schema_mapping_incomplete",M.audit(self.crm,self.legacy)["blockers"])
    def test_aggregate_counts_only(self):
        with sqlite3.connect(self.legacy) as c:
            c.execute("INSERT INTO outbox(msgid,status) VALUES ('fake@example.test','sending')")
        r=M.audit(self.crm,self.legacy)
        self.assertEqual(r["legacy_ambiguous_sending"],1)
        self.assertNotIn("fake@example.test",str(r))
    def test_readonly_connection_refuses_write(self):
        c=M.connect_readonly(self.crm)
        with self.assertRaises(sqlite3.OperationalError):
            c.execute("CREATE TABLE forbidden (id INTEGER)")
        c.close()
    def test_missing_database_fails_closed(self):
        with self.assertRaises(FileNotFoundError):
            M.audit(Path(self.tmp.name)/"missing.sqlite",self.legacy)
if __name__=="__main__":unittest.main()
