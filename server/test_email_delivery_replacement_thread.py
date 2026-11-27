"""Synthetic replacement email: exact RFC thread/content clone, no SMTP or live DB."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request

import db
import email_outbox_service as EOS
import email_engagement_service as ENG
import router_email as ROUTER


class DeliveryReplacementThreadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="synthetic_email_replace_")
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "synthetic.db")
        conn = self.conn()
        db.init_db(conn)
        conn.execute("""INSERT INTO customers(id,name,owner_user_id)
                        VALUES('CUS-TEST','Synthetic COLORIST','usr_alex')""")
        conn.execute("""INSERT INTO contacts(id,customer_id,name,email)
                        VALUES('CON-TEST','CUS-TEST','Synthetic Buyer',
                               'buyer@synthetic.example')""")
        self.att = json.dumps(["a/synthetic_catalogue.pdf", "a/synthetic_944.pdf",
                               "a/synthetic_783.pdf", "a/synthetic_622.pdf"])
        self.refs = json.dumps(["<prev@synthetic.example>",
                                "<inbound@synthetic.example>"])
        conn.execute("""INSERT INTO email_outbox(
            id,customer_id,contact_id,to_addr,cc,subject,body_text,body_html,
            attachments_json,send_at_beijing,reply_to_inbound_id,in_reply_to,
            references_json,status,approval_status,sales_owner_user_id,
            mailbox_account_id,sender_identity_hash,signature_snapshot_hash,
            smtp_status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'delivery_unconfirmed','approved',
                   'usr_alex','mail_alex_lanjing','sender-identity','signature',
                   'delivery_unknown','2026-11-16','2026-11-16')""",
            ('EML-0901','CUS-TEST','CON-TEST','buyer@synthetic.example',
             'iris@lanjingchemical.com','Re: Synthetic polymer additives',
             'A reply with four attachments.\n\nBest regards, Alex',
             '<p>A reply with four attachments.</p><p>Alex</p>',
             self.att,'2026-11-16 20:55','INB-SYNTH',
             '<inbound@synthetic.example>',self.refs))
        conn.commit()
        conn.close()
        self.request = Request({"type":"http","method":"POST","headers":[]})
        self.request.state.crm_user_id = 'usr_alex'

    def conn(self):
        c=sqlite3.connect(self.db_path)
        c.row_factory=sqlite3.Row
        return c

    def clone_identity(self, conn, email_id):
        row=dict(conn.execute('SELECT * FROM email_outbox WHERE id=?',(email_id,)).fetchone())
        bound={**row,'sales_owner_user_id':'usr_alex',
               'mailbox_account_id':'mail_alex_lanjing',
               'sender_identity_hash':'sender-identity',
               'signature_snapshot_hash':'signature'}
        digest=EOS.compute_content_hash(bound)
        conn.execute('''UPDATE email_outbox SET sales_owner_user_id=?,
                 mailbox_account_id=?,sender_identity_hash=?,
                 signature_snapshot_hash=?,content_hash=? WHERE id=?''',
                 ('usr_alex','mail_alex_lanjing','sender-identity',
                  'signature',digest,email_id))

    def attempt(self, **changes):
        args=dict(send_at_beijing='2040-01-03 09:00',
                  acknowledge_duplicate_risk=True,
                  reason='Synthetic original delivery is unconfirmed')
        args.update(changes)
        with (patch.object(ROUTER,'get_conn',self.conn),
              patch.object(ROUTER.EOS,'resolve_attachments',return_value=['file'] * 4),
              patch.object(ROUTER.MULTI_EMAIL,'freeze_new_draft',self.clone_identity),
              patch.object(ROUTER.SV,'log_change',return_value=None)):
            return ROUTER.create_delivery_replacement_draft(
                'EML-0901',ROUTER.DeliveryReplacementIn(**args),self.request)

    def test_clone_is_exact_and_old_remains_unchanged(self):
        before=self.conn()
        old_before=dict(before.execute(
            "SELECT * FROM email_outbox WHERE id='EML-0901'").fetchone())
        before.close()
        result=self.attempt()
        self.assertEqual(result['status'],'awaiting_approval')
        self.assertNotEqual(result['id'],'EML-0901')
        conn=self.conn()
        old_after=dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id='EML-0901'").fetchone())
        new=dict(conn.execute('SELECT * FROM email_outbox WHERE id=?',
                              (result['id'],)).fetchone())
        self.assertEqual(old_before,old_after)
        for key in ('customer_id','contact_id','to_addr','cc','subject',
                    'body_text','body_html','attachments_json',
                    'reply_to_inbound_id','in_reply_to','references_json',
                    'mailbox_account_id','sales_owner_user_id'):
            self.assertEqual(new[key],old_before[key],key)
        self.assertEqual(new['status'],'awaiting_approval')
        self.assertEqual(new['approval_status'],'awaiting_approval')
        self.assertIsNone(new['approved_at'])
        self.assertIsNone(new['smtp_message_id'])
        self.assertIsNone(new['sent_at'])
        self.assertIsNone(new['task_id'])
        self.assertEqual(new['content_hash'],EOS.compute_content_hash(new))
        self.assertEqual(json.loads(new['ai_metadata_json'])['replacement_of'],
                         'EML-0901')
        conn.close()

    def test_cannot_create_duplicate_replacement(self):
        self.attempt()
        with self.assertRaises(HTTPException) as exc:
            self.attempt()
        self.assertEqual(exc.exception.status_code,409)

    def test_tracked_failed_source_gets_clean_new_tracking_identity(self):
        conn=self.conn()
        ENG.migrate_empty_schema(conn)
        before=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-0901'").fetchone())
        tracked,tokens,links=ENG.render_approved_preview(
            '<p>A reply with four attachments.</p><p>Alex</p>',
            before['body_text'],'https://tracking.example.test')
        conn.execute("UPDATE email_outbox SET body_html=? WHERE id='EML-0901'",(tracked,))
        row=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-0901'").fetchone())
        conn.execute("""INSERT INTO email_engagement_manifests
            (email_id,customer_id,contact_id,sender_user_id,rendered_hash,
             policy_version,created_at_utc) VALUES(?,?,?,?,?,?,?)""",
            ('EML-0901','CUS-TEST','CON-TEST','usr_alex',
             EOS.compute_content_hash(row),'opt-in-v1',ENG.utc_now()))
        for token in tokens:
            conn.execute("""INSERT INTO email_engagement_tokens
                (token_hash,email_id,kind,link_id,expires_at_utc)
                VALUES(?,?,?,?,?)""",
                (token['hash'],'EML-0901',token['kind'],token['link_id'],ENG.utc_now()))
        conn.commit();conn.close()

        result=self.attempt()
        conn=self.conn()
        new=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                              (result['id'],)).fetchone())
        old=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-0901'").fetchone())
        self.assertIn('/o/',old['body_html'])
        self.assertNotIn('/o/',new['body_html'])
        self.assertEqual(new['body_html'],'<p>A reply with four attachments.</p><p>Alex</p>')
        self.assertEqual(new['body_text'],old['body_text'])
        self.assertEqual(new['attachments_json'],old['attachments_json'])
        self.assertEqual(new['references_json'],old['references_json'])
        self.assertEqual(new['content_hash'],EOS.compute_content_hash(new))
        conn.close()

    def test_identity_mismatch_rolls_back(self):
        with patch.object(self,'clone_identity',side_effect=ValueError('identity mismatch')):
            with self.assertRaises(ValueError):
                self.attempt()
        conn=self.conn()
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],1)
        conn.close()


if __name__=='__main__':
    unittest.main()
