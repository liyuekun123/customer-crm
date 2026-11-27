"""Evidence-bound synthetic website inquiry response; no SMTP or live customer edits."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import db
import email_local_hours_policy as HOURS
import lanjing_initial_outreach_service as FIRST
import lanjing_web_form_reply_evidence as WEB


class WebsiteReplyApprovalGateTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="lj_web_form_reply_",suffix=".sqlite3")
        os.close(fd);os.unlink(self.path)
        self.addCleanup(lambda:os.unlink(self.path) if os.path.exists(self.path) else None)
        self.conn=db.get_conn(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.to="buyer@fictional-contact.example"
        self.conn.execute("""INSERT INTO customers(id,name,status,owner_user_id,excluded)
            VALUES('CUS-WEB','Synthetic Polymer Buyer','待开发','usr_alex',0)""")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,email,is_do_not_send,verify_result)
            VALUES('CON-WEB','CUS-WEB',?,0,'待核验')""",(self.to,))
        self.conn.execute("""INSERT INTO events(id,customer_id,contact_id,channel,
            direction,event_type,source,message_id)
            VALUES('EVT-WEB','CUS-WEB','CON-WEB','web_form','in','询价',
             'lanjingchemical.com website form','website:fake')""")
        self.conn.execute("""INSERT INTO tasks(id,customer_id,action,task_type,trigger_type,
            source_event_id,status,is_send)
            VALUES('TSK-WEB','CUS-WEB','回复官网询盘','reply_review',
                'website_inquiry','EVT-WEB','open',0)""")
        meta=json.dumps({"manual_recipient_authorization":{
            "source":"crm_user_editor","addresses":[self.to],"at":"2026-11-09 09:44:31"}})
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,
            task_id,to_addr,subject,body_text,ai_metadata_json,
            created_at,updated_at,status,approval_status,send_at_beijing)
            VALUES('EML-WEB','CUS-WEB','CON-WEB','TSK-WEB',?,'test',
              'test mail','{}','2026-11-09 09:44:31','2026-11-09 09:44:31',
              'awaiting_approval','awaiting_approval','2099-11-09 10:00')""".replace("'{}'", "?"),(self.to,meta))
        self.conn.execute("""INSERT INTO change_log(entity,entity_id,field,actor,
            old_value,new_value,changed_at) VALUES('email_outbox','EML-WEB',
            'created','web',NULL,'awaiting_approval','2026-11-09 09:44:31')""")
        self.conn.commit()

    def item(self):
        return dict(self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-WEB'").fetchone())

    def test_proven_website_inquiry_skips_only_cold_copy_and_unknown_timezone(self):
        # The V3 copy policy no longer requires a country word. Prove the
        # actual surviving cold-thread rule would reject a Re: subject,
        # while genuine first-party form evidence permits the reply.
        self.conn.execute("UPDATE email_outbox SET subject='Re: test' WHERE id='EML-WEB'")
        self.conn.commit()
        row=self.item()
        self.assertTrue(WEB.verified_manual_form_response(self.conn,row))
        self.assertIn("首次开发不能伪造 Re/Fw 邮件线程",FIRST.copy_errors(row['subject'],row['body_text']))
        with (patch.object(FIRST.LBC,'PUBLIC_BRAND','lanjing'),
              patch.object(FIRST,'_facts',return_value=({'id':'CUS-WEB','country':None},{})),
              patch.object(FIRST,'_restriction_errors',return_value=[]),
              patch.object(FIRST.LBC,'allowed_products',return_value=[]),
              patch.object(FIRST.LBC,'validate_customer_facing_text',return_value=[])):
            self.assertEqual(FIRST.approval_errors(self.conn,row),[])
        self.assertEqual(HOURS.plan_errors(self.conn,row,'approve'),[])
        self.assertEqual(HOURS.plan_errors(self.conn,row,'schedule',
            ref=datetime(2099,11,8,10,0,tzinfo=ZoneInfo('Asia/Shanghai'))),[])
        self.assertTrue(HOURS.plan_errors(self.conn,row,'send_now'))
        self.assertTrue(HOURS.plan_errors(self.conn,row,'schedule',
            ref=datetime(2099,11,10,10,0,tzinfo=ZoneInfo('Asia/Shanghai'))))

    def test_physical_worker_rechecks_web_form_evidence_and_due_bounds(self):
        from pathlib import Path
        import multi_sales_employee_smtp_worker as WORKER
        job={'external_id':'EML-WEB','owner_user_id':'usr_alex',
             'mailbox_account_id':'mail_alex_fake'}
        # Purely synthetic fixture; the guard only looks up these exact keys.
        self.conn.execute('PRAGMA foreign_keys=OFF')
        self.conn.execute("UPDATE email_outbox SET sales_owner_user_id=?,mailbox_account_id=? WHERE id=?",('usr_alex','mail_alex_fake','EML-WEB'))
        self.conn.commit()
        self.conn.execute('PRAGMA foreign_keys=ON')
        with patch.object(WORKER,'_owner_active',return_value=True):
            # First-party web inquiry is not outbound cold prospecting,
            # even when customer country/timezone are missing.
            WORKER._commercial_send_guard(Path(self.path),job,
                now_beijing='2099-11-09 10:01:00')
            with self.assertRaises(WORKER.SMTPWorkerRefused):
                WORKER._commercial_send_guard(Path(self.path),job,
                    now_beijing='2099-11-09 09:59:59')
            with self.assertRaises(WORKER.SMTPWorkerRefused):
                WORKER._commercial_send_guard(Path(self.path),job,
                    now_beijing='2099-11-09 14:01:00')
            self.conn.execute("UPDATE events SET source='unknown_form' WHERE id='EVT-WEB'")
            self.conn.commit()
            with self.assertRaises(WORKER.SMTPWorkerRefused):
                WORKER._commercial_send_guard(Path(self.path),job,
                    now_beijing='2099-11-09 10:01:00')

    def test_wrong_contact_event_or_source_reverts_to_cold_gates(self):
        for sql in (
            "UPDATE events SET contact_id=NULL WHERE id='EVT-WEB'", 
            "UPDATE events SET source='user_supplied' WHERE id='EVT-WEB'",
            "UPDATE tasks SET task_type='first_touch' WHERE id='TSK-WEB'",
            "UPDATE email_outbox SET to_addr='victim@fictional-contact.example' WHERE id='EML-WEB'",
            "UPDATE email_outbox SET cc='colleague@fictional-contact.example' WHERE id='EML-WEB'",
            "UPDATE email_outbox SET ai_provider='codex' WHERE id='EML-WEB'",
            "DELETE FROM change_log WHERE entity_id='EML-WEB'",
            "UPDATE contacts SET is_do_not_send=1 WHERE id='CON-WEB'",
        ):
            self.conn.execute('SAVEPOINT synthetic_case')
            self.conn.execute(sql)
            row=self.item()
            with self.subTest(sql=sql):
                self.assertFalse(WEB.verified_manual_form_response(self.conn,row))
                self.assertTrue(any('时区' in x for x in HOURS.plan_errors(self.conn,row,'approve')))
            self.conn.execute('ROLLBACK TO synthetic_case')
            self.conn.execute('RELEASE synthetic_case')


if __name__=="__main__":
    unittest.main()
