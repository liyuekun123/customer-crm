"""Mock-only external Mailbird Sent import; never touches a real mailbox."""
import os
import tempfile
import unittest

import db
import external_sent_timeline_sync as SYNC


class MailbirdTimelineSyncTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="external-sent-",suffix=".db")
        os.close(fd);os.unlink(self.path)
        self.old=db.DB_PATH
        db.DB_PATH=self.path
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.c.execute(
            """INSERT INTO customers(id,name,status,first_touch_at,last_touch_at,
               created_at,updated_at) VALUES
               ('CUS-TEST','Fictional Buyer','已回复','2026-10-20 08:00:00',
                '2026-11-03 14:01:16','2026-10-20 08:00:00','2026-11-03 14:01:16')"""
        )
        self.c.execute(
            """INSERT INTO contacts(id,customer_id,email,is_primary)
               VALUES('CON-TEST','CUS-TEST','buyer@example.net',1)"""
        )
        for i,at in ((1,'2026-11-02 16:33:46'),(2,'2026-11-03 14:01:16')):
            self.c.execute(
                """INSERT INTO events(id,customer_id,contact_id,channel,direction,
                   event_type,occurred_at_bj,created_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (f'EVT-IN-{i}','CUS-TEST','CON-TEST','email','in',
                 '客户回复',at,at)
            )
            self.c.execute(
                """INSERT INTO email_inbound(
                   id,imap_folder,imap_uid,message_id,customer_id,from_addr,
                   kind,match_status,received_at_bj,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (f'INB-{i}','INBOX',str(i),f'<inbound-{i}@example.net>',
                 'CUS-TEST','buyer@example.net','reply','applied',at,at,at)
            )
        self.c.execute(
            """INSERT INTO tasks(id,customer_id,event_id,source_event_id,kind,task_type,
               note,action,status,created_at,updated_at)
               VALUES('TSK-TEST','CUS-TEST','EVT-IN-2','EVT-IN-2','action',
                      'reply_review','【客户新回复待处理】','客户回复审核','open',
                      '2026-11-03 14:01:16','2026-11-03 14:01:16')"""
        )
        self.c.execute(
            """INSERT INTO email_outbox(id,customer_id,task_id,reply_to_inbound_id,
               status,approval_status,created_at,updated_at)
               VALUES('EML-PENDING','CUS-TEST','TSK-TEST','INB-2',
                      'awaiting_approval','awaiting_approval',
                      '2026-11-03 15:30:00','2026-11-03 15:30:00')"""
        )
        self.c.commit()

    def tearDown(self):
        self.c.close()
        db.DB_PATH=self.old
        if os.path.exists(self.path):os.unlink(self.path)

    @staticmethod
    def records():
        shared={'kind':'mailbox_only','reason':'self_message','folder':'INBOX.Sent',
                'from_addr':'alex@lanjingchemical.com','to':['buyer@example.net'],
                'subject':'Re: Example offer','body_truncated':False}
        return [
            {**shared,'uid':'235','message_id':'<Mailbird-attachment@lanjingchemical.com>',
             'received_at_bj':'2026-11-02 16:52:52',
             'in_reply_to':'<inbound-1@example.net>',
             'attachments':[{'filename':'AO-168_COA_LANJING.pdf'},
                            {'filename':'AO-B215_COA_LANJING.pdf'}],
             'body_text':'Dear Buyer, I reattached both COAs as requested.'},
            {**shared,'uid':'252','message_id':'<Mailbird-quote@lanjingchemical.com>',
             'received_at_bj':'2026-11-03 16:12:12',
             'in_reply_to':'<inbound-2@example.net>',
             'attachments':[],
             'body_text':('FOB Qingdao Port\nAO-B215 14,000 + 14,000kg USD 2.90/kg\n'
                          'AO-168 6,000 + 6,000kg USD 3.05/kg')},
        ]

    def sync(self,records=None,dry_run=False,**kw):
        return SYNC.reconcile(
            self.c,customer_id='CUS-TEST',mailbox='alex@lanjingchemical.com',
            recipient='buyer@example.net',records=self.records() if records is None else records,
            sent_uidvalidity='1792367162',expected_uids={'235','252'},
            stale_quote_draft='EML-PENDING',dry_run=dry_run,**kw)

    def test_preview_is_read_only_then_imports_exact_two_events_and_cancels_only_draft(self):
        report=self.sync(dry_run=True)
        self.assertEqual(len(report['imported']),2)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM events WHERE direction='out'"
        ).fetchone()[0],0)
        result=self.sync()
        self.c.commit()
        self.assertEqual(len(result['imported']),2)
        self.assertEqual(result['cancelled_unapproved_draft'],'EML-PENDING')
        self.assertIn('TSK-TEST',result['completed_reply_tasks'])
        self.assertEqual(self.c.execute(
            "SELECT status,approval_status,sent_at FROM email_outbox WHERE id='EML-PENDING'"
        ).fetchone()[:],('cancelled','revoked',None))
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TSK-TEST'"
        ).fetchone()[0],'done')
        self.assertEqual(self.c.execute(
            "SELECT last_touch_at FROM customers WHERE id='CUS-TEST'"
        ).fetchone()[0],'2026-11-03 16:12:12')
        timeline=self.c.execute(
            "SELECT message_id,occurred_at_bj,event_type,attachments,source FROM events "
            "WHERE customer_id='CUS-TEST' AND direction='out' ORDER BY occurred_at_bj"
        ).fetchall()
        self.assertEqual([r['event_type'] for r in timeline],['资料补发','报价'])
        self.assertTrue(all('Mailbird' in r['source'] for r in timeline))
        self.assertIn('AO-168_COA_LANJING.pdf',timeline[0]['attachments'])
        self.assertEqual(self.sync()['imported'],[])
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM events WHERE customer_id='CUS-TEST' AND direction='out'"
        ).fetchone()[0],2)

    def test_rejects_tampered_sender_recipient_parent_and_missing_quote(self):
        for edit in (
            lambda r:r[0].update(to=['stranger@example.net']),
            lambda r:r[0].update(from_addr='other@lanjingchemical.com'),
            lambda r:r[0].update(in_reply_to='<unknown@example.net>'),
            lambda r:r[1].update(body_text='No prices yet'),
            lambda r:r[0].update(attachments=[]),
        ):
            records=self.records()
            edit(records)
            with self.subTest(edit=edit):
                with self.assertRaises(ValueError):
                    self.sync(records=records)
                self.assertEqual(self.c.execute(
                    "SELECT COUNT(*) FROM events WHERE direction='out'"
                ).fetchone()[0],0)

    def test_does_not_cancel_approved_or_scheduled_draft(self):
        self.c.execute(
            """UPDATE email_outbox SET status='approved',approval_status='approved',
               approved_at='2026-11-03 15:40:00'
               WHERE id='EML-PENDING'"""
        )
        self.c.commit()
        with self.assertRaisesRegex(ValueError,'human/dispatch commitment'):
            self.sync()
        self.c.rollback()
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM events WHERE direction='out'"
        ).fetchone()[0],0)


if __name__=='__main__':
    unittest.main()
