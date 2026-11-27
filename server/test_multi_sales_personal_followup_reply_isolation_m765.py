"""Personal SMTP follow-up reply isolation; in-memory business regression."""
import sqlite3,unittest
import email_followup_service as F
class Tests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.executescript("""
          CREATE TABLE email_inbound(customer_id TEXT,mailbox_account_id TEXT,
            kind TEXT,match_status TEXT,received_at_bj TEXT);
          CREATE TABLE events(customer_id TEXT,direction TEXT,event_type TEXT,
            occurred_at_bj TEXT);
        """)
        self.c.execute("INSERT INTO email_inbound VALUES(?,?,?,?,?)",
          ("C1","iris-account","reply","applied","2026-11-06 12:00:00"))
        self.c.execute("INSERT INTO events VALUES(?,?,?,?)",
          ("C1","in","客户回复","2026-11-06 12:00:00"))
    def tearDown(self):self.c.close()
    def test_iris_reply_stops_iris(self):
        self.assertTrue(F._has_real_reply_after(self.c,"C1","2026-11-05 10:00:00","iris-account"))
    def test_iris_reply_does_not_claim_alex_mailbox(self):
        self.assertFalse(F._has_real_reply_after(self.c,"C1","2026-11-05 10:00:00","alex-account"))
    def test_legacy_customer_wide_still_stops(self):
        self.assertTrue(F._has_real_reply_after(self.c,"C1","2026-11-05 10:00:00"))
    def test_old_reply_does_not_stop(self):
        self.assertFalse(F._has_real_reply_after(self.c,"C1","2026-11-07 10:00:00","iris-account"))
    def test_unattributed_event_not_personal_proof(self):
        self.c.execute("DELETE FROM email_inbound")
        self.assertFalse(F._has_real_reply_after(self.c,"C1","2026-11-05 10:00:00","iris-account"))
    def test_unapplied_inbound_not_stop(self):
        self.c.execute("UPDATE email_inbound SET match_status='unmatched'")
        self.assertFalse(F._has_real_reply_after(self.c,"C1","2026-11-05 10:00:00","iris-account"))
    def test_missing_anchor_fails_closed(self):
        self.assertTrue(F._has_real_reply_after(self.c,"C1",None,"alex-account"))
if __name__=="__main__":unittest.main()
