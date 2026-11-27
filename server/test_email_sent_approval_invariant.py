import sqlite3, unittest
import email_outbox_service as EOS

class SentApprovalInvariantTest(unittest.TestCase):
    def test_hash_backfill_never_reopens_sent_history(self):
        c=sqlite3.connect(":memory:"); c.row_factory=sqlite3.Row
        c.execute("""create table email_outbox(id text primary key,to_addr text,cc text,subject text,body_text text,body_html text,attachments_json text,status text,approval_status text,content_hash text,approved_content_hash text)""")
        row={"to_addr":"a@example.com","cc":"","subject":"s","body_text":"b","body_html":"","attachments_json":"[]"}
        current=EOS.compute_content_hash(row)
        c.execute("insert into email_outbox values(?,?,?,?,?,?,?,?,?,?,?)",("E1","a@example.com","","s","b","","[]","sent","approved","stale","old-approved-hash"))
        EOS.backfill_content_hashes(c)
        r=c.execute("select * from email_outbox where id='E1'").fetchone()
        self.assertEqual(r["content_hash"],current)
        self.assertEqual(r["approval_status"],"approved")

    def test_hash_backfill_still_invalidates_pre_send_approval(self):
        c=sqlite3.connect(":memory:"); c.row_factory=sqlite3.Row
        c.execute("""create table email_outbox(id text primary key,to_addr text,cc text,subject text,body_text text,body_html text,attachments_json text,status text,approval_status text,content_hash text,approved_content_hash text)""")
        c.execute("insert into email_outbox values(?,?,?,?,?,?,?,?,?,?,?)",("E2","a@example.com","","s","changed","","[]","approved","approved","stale","old-approved-hash"))
        EOS.backfill_content_hashes(c)
        r=c.execute("select status,approval_status from email_outbox where id='E2'").fetchone()
        self.assertEqual(tuple(r),("awaiting_approval","awaiting_approval"))

    def test_same_task_sent_sibling_blocks_any_replacement_dispatch(self):
        c=sqlite3.connect(":memory:"); c.row_factory=sqlite3.Row
        c.execute("""create table email_outbox(
            id text primary key,task_id text,status text,sent_at text,crm_event_id text,
            smtp_status text,updated_at text,created_at text
        )""")
        c.execute("insert into email_outbox values(?,?,?,?,?,?,?,?)",
                  ("E-SENT","TSK-1","sent","2026-09-25 17:20:31","EVT-1","sent","2026-09-25 17:20:41","2026-09-25 17:09:52"))
        c.execute("insert into email_outbox values(?,?,?,?,?,?,?,?)",
                  ("E-OLD","TSK-1","failed",None,None,"failed","2026-09-25 14:30:10","2026-09-25 13:36:42"))
        hit=EOS.successful_sibling_dispatch(c,{"id":"E-OLD","task_id":"TSK-1"})
        self.assertIsNotNone(hit)
        self.assertEqual(hit["id"],"E-SENT")

    def test_different_task_sent_email_does_not_block_dispatch(self):
        c=sqlite3.connect(":memory:"); c.row_factory=sqlite3.Row
        c.execute("""create table email_outbox(
            id text primary key,task_id text,status text,sent_at text,crm_event_id text,
            smtp_status text,updated_at text,created_at text
        )""")
        c.execute("insert into email_outbox values(?,?,?,?,?,?,?,?)",
                  ("E-SENT","TSK-OTHER","sent","2026-09-25 17:20:31","EVT-1","sent","2026-09-25 17:20:41","2026-09-25 17:09:52"))
        self.assertIsNone(EOS.successful_sibling_dispatch(c,{"id":"E-NEW","task_id":"TSK-1"}))

if __name__ == "__main__": unittest.main()
