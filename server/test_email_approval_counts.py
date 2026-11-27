import datetime
import os
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import db
import router_email as RE


class EmailApprovalCountsTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="email-approval-counts-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        conn = db.get_conn(self.path)
        db.init_db(conn)
        now = datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
        today = now.date().isoformat()
        yesterday = (now.date() - datetime.timedelta(days=1)).isoformat()
        conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-COUNT','Count Test','跟进中',?,?)""",
            (today + " 08:00:00", today + " 08:00:00"),
        )
        rows = [
            ('EML-TODAY-1','sent',today + ' 09:00:00'),
            ('EML-TODAY-2','sent_archive_failed',today + ' 10:00:00'),
            ('EML-YDAY-1','sent',yesterday + ' 18:00:00'),
        ]
        for email_id, status, sent_at in rows:
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,status,approval_status,sent_at,updated_at
                   ) VALUES(?,?,?,'approved',?,?)""",
                (email_id, 'CUS-COUNT', status, sent_at, sent_at),
            )
        conn.commit()
        conn.close()

    def tearDown(self):
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_email_approval_counts_include_beijing_today_sent(self):
        with patch.object(RE, 'get_conn', side_effect=lambda: db.get_conn(self.path)):
            out = RE.list_email_approvals(sent_history_limit=0)
        self.assertEqual(out['counts']['sent'], 3)
        self.assertEqual(out['counts']['sent_today'], 2)
        self.assertEqual(out['sent_history'], [])


if __name__ == '__main__':
    unittest.main()
