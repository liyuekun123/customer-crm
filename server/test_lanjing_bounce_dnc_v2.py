"""Synthetic production-shaped DSNs; no customer or SMTP side effects."""
import sqlite3
import unittest
from unittest.mock import patch
import db
import email_bounce_service as B
import lanjing_bounce_false_dnc_reconcile as R


CASES=(
    ('5.4.14','smtp; 554 5.4.14 Hop count exceeded - possible mail loop',False),
    ('5.4.1','smtp; 550 5.4.1 Recipient address rejected: Access denied',True),
    ('5.0.0','smtp;host example says 550 5.4.1 Recipient address rejected: Access denied',True),
    ('5.1.1','smtp;550-5.1.1 The email account that you tried to reach does not exist',True),
    ('5.0.0','smtp; 550 No Such User Here',True),
    ('5.7.1','smtp; 550 sender blocked by policy',False),
)


class DsnIdentityClassificationTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO customers(id,name) VALUES('CUS-SYN','Synthetic Customer')")
        self.conn.execute("""INSERT INTO contacts(id,customer_id,email,verify_result,
            is_do_not_send,email_status,is_primary)
            VALUES('CON-SYN','CUS-SYN','test@synthetic.example','通过',0,'unverified',1)""")
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,
            to_addr,subject,status,approval_status,sent_at,smtp_message_id)
            VALUES('EML-SYN','CUS-SYN','CON-SYN','test@synthetic.example',
            'Synthetic offer','sent','approved','2026-11-24 10:00:00',
            '<synthetic-outbound@synthetic.example>')""")
        self.conn.commit()

    def _ingest(self,status,diagnostic,uid):
        return B.ingest_bounce(self.conn,dict(folder='INBOX',imap_uidvalidity='77',
            uid=str(uid),recipient='test@synthetic.example',action='failed',
            status_code=status,diagnostic=diagnostic,
            original_message_id='<synthetic-outbound@synthetic.example>',
            original_subject='Synthetic offer',original_recipient_confirmed=True,
            bounced_at='2026-11-24 11:00:00'))

    def test_distinct_dsn_classes(self):
        for code,diag,expected in CASES:
            with self.subTest(code=code,diagnostic=diag):
                payload={'action':'failed','status_code':code,'diagnostic':diag}
                self.assertEqual(B.proven_missing_mailbox(payload),expected)
                self.assertEqual(B.classify_permanent_bounce(payload)['recipient_invalid'],expected)
        self.assertFalse(B.proven_missing_mailbox(dict(action='delayed',
            status_code='5.1.1',diagnostic='no such user')))

    def test_routing_bounce_holds_for_review_but_never_permanent_dnc(self):
        result=self._ingest('5.4.14',CASES[0][1],101)
        self.assertTrue(result['permanent'])
        self.assertFalse(result['recipient_invalid'])
        self.assertEqual(result['delivery_status'],'bounced')
        contact=self.conn.execute('select * from contacts where id=?',('CON-SYN',)).fetchone()
        self.assertEqual(contact['is_do_not_send'],0)
        self.assertEqual(contact['email_status'],'delivery_issue')
        self.assertEqual(contact['verify_result'],'待核验')
        self.assertEqual(self.conn.execute('select count(*) from email_bounces').fetchone()[0],1)
        notice=self.conn.execute('select kind from crm_notifications limit 1').fetchone()
        self.assertEqual(notice['kind'],'email_delivery_issue')
        import email_followup_service as EFS
        self.assertEqual(EFS._sendable_contacts(self.conn,'CUS-SYN'),[])
        self.assertIsNotNone(B.has_blocking_bounce(self.conn,'test@synthetic.example'))

    def test_exchange_541_access_denied_marks_hard_bounce_and_blocks_followup(self):
        result=self._ingest('5.4.1',CASES[1][1],104)
        self.assertTrue(result['permanent'])
        self.assertTrue(result['recipient_invalid'])
        contact=self.conn.execute('select * from contacts where id=?',('CON-SYN',)).fetchone()
        self.assertEqual(contact['is_do_not_send'],1)
        self.assertEqual(contact['verify_result'],'退信')
        self.assertEqual(contact['email_status'],'bounce')
        import email_followup_service as EFS
        self.assertEqual(EFS._sendable_contacts(self.conn,'CUS-SYN'),[])

    def test_nonexistent_address_still_hard_bounced(self):
        result=self._ingest('5.1.1',CASES[3][1],102)
        self.assertTrue(result['recipient_invalid'])
        contact=self.conn.execute('select * from contacts where id=?',('CON-SYN',)).fetchone()
        self.assertEqual(contact['is_do_not_send'],1)
        self.assertEqual(contact['verify_result'],'退信')

    def test_original_optout_is_not_erased_by_new_delivery_problem(self):
        self.conn.execute("UPDATE contacts SET is_do_not_send=1,verify_result='禁止联系' WHERE id='CON-SYN'")
        result=self._ingest('5.4.14',CASES[0][1],103)
        self.assertFalse(result['recipient_invalid'])
        contact=self.conn.execute('select * from contacts where id=?',('CON-SYN',)).fetchone()
        self.assertEqual(contact['is_do_not_send'],1)
        self.assertEqual(contact['verify_result'],'禁止联系')

    def test_legacy_false_dnc_corrected_once_by_maintenance_only(self):
        # Genuine routing-loop false DNC (5.4.14) can be corrected to delivery_issue
        # while still remaining blocked from autonomous follow-up/sending.
        B._mark_contacts(self.conn,'CUS-SYN','test@synthetic.example',
                         preferred_id='CON-SYN',reason=CASES[0][1],when='2026-11-24 22:00:00')
        self.conn.execute("""INSERT INTO email_bounces(id,imap_folder,imap_uidvalidity,
            imap_uid,recipient,action,status_code,diagnostic,bounced_at,outbox_id,
            customer_id,contact_id,match_status)
            VALUES('BNC-SYN','INBOX','77','101','test@synthetic.example',
            'failed','5.4.14',?,'2026-11-24 22:00:00','EML-SYN','CUS-SYN',
            'CON-SYN','applied')""",(CASES[0][1],))
        before=self.conn.total_changes
        preview=R.reconcile(self.conn,apply=False)
        self.assertEqual(len(preview['eligible']),1)
        self.assertEqual(self.conn.total_changes,before)
        self.assertEqual(R.reconcile(self.conn,apply=True)['corrected'],['CON-SYN'])
        self.assertEqual(R.reconcile(self.conn,apply=True)['corrected'],[])
        contact=self.conn.execute('select * from contacts where id=?',('CON-SYN',)).fetchone()
        self.assertEqual((contact['is_do_not_send'],contact['verify_result'],
                          contact['email_status']),(0,'待核验','delivery_issue'))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM change_log WHERE field=?",
                           (R.VERSION,)).fetchone()[0],1)
        outbox=self.conn.execute("SELECT status,sent_at FROM email_outbox WHERE id='EML-SYN'").fetchone()
        self.assertEqual(tuple(outbox),('sent','2026-11-24 10:00:00'))

    def test_real_missing_mailbox_or_owner_optout_not_reconciled(self):
        B._mark_contacts(self.conn,'CUS-SYN','test@synthetic.example',
                         preferred_id='CON-SYN',reason=CASES[3][1],when='2026-11-24 22:00:00')
        self.conn.execute("""INSERT INTO email_bounces(id,imap_folder,
            imap_uidvalidity,imap_uid,recipient,action,status_code,diagnostic,
            customer_id,contact_id,outbox_id,match_status)
            VALUES('BNC-SYN','INBOX','77','101','test@synthetic.example',
            'failed','5.1.1',?,'CUS-SYN','CON-SYN','EML-SYN','applied')""",(CASES[3][1],))
        self.assertEqual(R.reconcile(self.conn,apply=True)['corrected'],[])

    def test_quarantined_fast_bounce_is_recovered_once_sent_receipt_arrives(self):
        import json
        import multi_sales_inbound_pipeline as PIPE
        self.conn.execute("UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-SYN'")
        self.conn.execute("UPDATE email_outbox SET sales_owner_user_id='usr_alex', mailbox_account_id='mail_alex_lanjing' WHERE id='EML-SYN'")
        proof={'verified':True,'version':'m710-ed25519-imap-scan-v1','key_id':'key1','scan_sha256':'a'*64}
        record={
            'kind':'bounce','uid':'114','_imap_receipt_proof':proof,
            'bounces':[{
                'action':'failed','status_code':'5.4.1','diagnostic':CASES[1][1],
                'recipient':'test@synthetic.example',
                'original_message_id':'<synthetic-outbound@synthetic.example>',
                'original_subject':'Synthetic offer','original_recipient_confirmed':True,
                'bounced_at':'2026-11-24 10:00:04',
            }],
        }
        self.conn.execute(
            """INSERT INTO email_account_message_receipts(account_id,stream,folder,uidvalidity,uid,event_id)
               VALUES('mail_alex_lanjing','bounces','INBOX','77',114,NULL)"""
        )
        self.conn.execute(
            """INSERT INTO email_account_inbound_review(account_id,stream,folder,uidvalidity,uid,reason,evidence_json,assigned_user_id,status)
               VALUES('mail_alex_lanjing','bounces','INBOX','77',114,'original_message_not_unique_or_missing',?,'usr_alex','needs_review')""",
            (json.dumps(record),),
        )
        self.conn.commit()
        signed={'ok':True,'attestation_verified':True,'attestation_version':proof['version'],'attestation_key_id':proof['key_id']}
        count=PIPE.recover_signed_review_bounces(
            self.conn,owner_user_id='usr_alex',account_id='mail_alex_lanjing',
            stream='bounces',folder='INBOX',signed_scan=signed)
        self.assertEqual(count,1)
        contact=self.conn.execute("SELECT is_do_not_send,verify_result,email_status FROM contacts WHERE id='CON-SYN'").fetchone()
        self.assertEqual(tuple(contact),(1,'退信','bounce'))
        review=self.conn.execute("SELECT status,linked_customer_id FROM email_account_inbound_review WHERE uid=114").fetchone()
        self.assertEqual(tuple(review),('recovered','CUS-SYN'))

