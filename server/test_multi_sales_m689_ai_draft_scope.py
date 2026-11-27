"""M6-89 native employee AI draft attribution; synthetic records only."""
import os
import json
import sqlite3
import unittest
from unittest.mock import patch

import db
import email_outbox_service as EOS
import luoke_business_context as LBC
import multi_sales_email_policy as POLICY
import multi_sales_mailbox as MAIL
import email_followup_service as FOLLOW
import initial_outreach_ai as INITIAL
import agent_work_service as WORK
import email_ai_service as REPLY

class NativeEmployeeAIDraftTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        self.env=patch.dict(os.environ,{
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MULTI_USER_AUTH":"0",
            "CRM_OUTBOUND_BRAND":"lanjing"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.c.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_b','iris@lanjingchemical.com','Iris Synthetic','sales','active')""")
        self.c.execute("""INSERT INTO customers(id,name,owner_user_id,status)
            VALUES('CUS-B','Synthetic Plastics Ltd','usr_b','准备')""")
        self.c.execute("""INSERT INTO contacts(id,customer_id,email,name)
            VALUES('CON-B','CUS-B','buyer@example.test','Buyer Fictional')""")
        self.c.execute("""INSERT INTO channel_accounts(
            id,company_id,channel,address_normalized,verification_status,enabled)
            VALUES('MAIL-B','LANJING','email','iris@lanjingchemical.com','verified',0)""")
        self.c.execute("""INSERT INTO user_channel_bindings(
            user_id,account_id,permission,is_default,active)
            VALUES('usr_b','MAIL-B','owner',1,1)""")
        self.c.execute("""INSERT INTO crm_user_preferences(user_id,default_email_account_id)
            VALUES('usr_b','MAIL-B')""")
        self.c.execute("""INSERT INTO email_account_signatures(
            account_id,signature_text,signature_html,show_logo)
            VALUES('MAIL-B','Best regards,\\nIris Synthetic',
            '<div>Best regards,<br>Iris Synthetic</div>',0)""")
        self.c.commit()

    def seed(self,subject="Fictional additive supply",html_override=None):
        body=LBC.ensure_email_signature("Hello, this is a fictional supply note.")
        html_body=LBC.ensure_email_html_signature(body)
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,
            status,approval_status,to_addr,subject,body_text,body_html)
            VALUES('EML-B','CUS-B','CON-B','awaiting_approval','awaiting_approval',
                    'buyer@example.test',?,?,?)""",
            (subject,body,html_override if html_override is not None else html_body))
        return body,html_body

    def test_native_iris_freezes_sender_signature_even_when_transport_disabled(self):
        self.seed()
        result=POLICY.freeze_new_draft(self.c,'EML-B')
        self.assertTrue(result['changed'])
        self.assertEqual(result['mailbox_account_id'],'MAIL-B')
        self.assertFalse(result['ready'])
        row=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-B'").fetchone())
        self.assertEqual(row['sales_owner_user_id'],'usr_b')
        self.assertEqual(row['mailbox_account_id'],'MAIL-B')
        self.assertIn('Iris Synthetic',row['body_text'])
        self.assertNotIn('Alex Li',row['body_text'])
        self.assertIn('Iris Synthetic',row['body_html'])
        self.assertEqual(row['content_hash'],EOS.compute_content_hash(row))
        self.assertEqual(row['approval_status'],'awaiting_approval')
        self.assertIsNone(row['approved_content_hash'])
        self.assertIsNone(row['sent_at'])
        self.assertIsNone(row['email_mcp_msgid'])
        with self.assertRaises(MAIL.MailboxIdentityError):
            POLICY.freeze_new_draft(self.c,'EML-B')

    def test_missing_signature_or_untrusted_html_cannot_bind(self):
        self.c.execute("DELETE FROM email_account_signatures WHERE account_id='MAIL-B'")
        self.seed()
        with self.assertRaises(MAIL.MailboxIdentityError):
            POLICY.freeze_new_draft(self.c,'EML-B')
        row=self.c.execute("SELECT sales_owner_user_id,mailbox_account_id FROM email_outbox WHERE id='EML-B'").fetchone()
        self.assertEqual(row[:],(None,None))

    def test_noncanonical_template_cannot_impersonate_iris(self):
        self.seed(html_override='<div>Untrusted generated HTML</div>')
        with self.assertRaises(MAIL.MailboxIdentityError):
            POLICY.freeze_new_draft(self.c,'EML-B')
        row=self.c.execute("SELECT mailbox_account_id,content_hash FROM email_outbox WHERE id='EML-B'").fetchone()
        self.assertEqual(row[:],(None,None))

    def test_native_ai_requires_original_verified_sender_snapshot(self):
        self.seed()
        self.c.execute("""UPDATE email_outbox SET ai_provider='codex',
            ai_metadata_json='{}' WHERE id='EML-B'""")
        with self.assertRaisesRegex(MAIL.MailboxIdentityError,
                                    "sender snapshot missing or stale"):
            POLICY.freeze_new_draft(self.c,'EML-B')
        self.assertIsNone(self.c.execute(
            "SELECT mailbox_account_id FROM email_outbox WHERE id='EML-B'").fetchone()[0])
        sig=MAIL.signature_snapshot(self.c,'MAIL-B')
        self.c.execute("""UPDATE email_outbox SET ai_metadata_json=?
            WHERE id='EML-B'""",(json.dumps({'sender_binding':{
                'user_id':'usr_b','mailbox_account_id':'MAIL-B',
                'signature_hash':sig['snapshot_hash']}}),))
        result=POLICY.freeze_new_draft(self.c,'EML-B')
        self.assertEqual(result['mailbox_account_id'],'MAIL-B')
        self.assertFalse(result['ready'])

    def test_employee_signature_change_after_ai_prevents_write(self):
        self.seed()
        previous=MAIL.signature_snapshot(self.c,'MAIL-B')
        self.c.execute("UPDATE email_account_signatures SET version=2 WHERE account_id='MAIL-B'")
        self.c.execute("UPDATE email_outbox SET ai_provider='http',ai_metadata_json=? WHERE id='EML-B'",
            (json.dumps({'sender_binding':{'user_id':'usr_b',
             'mailbox_account_id':'MAIL-B',
             'signature_hash':previous['snapshot_hash']}}),))
        with self.assertRaisesRegex(MAIL.MailboxIdentityError,
                                    'sender snapshot missing or stale'):
            POLICY.freeze_new_draft(self.c,'EML-B')
        self.assertIsNone(self.c.execute(
            "SELECT mailbox_account_id FROM email_outbox WHERE id='EML-B'").fetchone()[0])

    def test_ai_first_touch_prompt_uses_employee_not_alex(self):
        context_seen=[]
        def provider(ctx):
            context_seen.append(ctx)
            return {'suggested_subject':'Antioxidant supply for polymers',
                    'suggested_body':'We source polymer additives from China. Could you connect me with the colleague handling sourcing?',
                    'confidence':0.9,'focus_products':[]}
        payload={'company_identity':dict(LBC.COMPANY),
                 'luoke_business_context':{'company':dict(LBC.COMPANY),
                                          'product_policy':{'sellable_product_catalog':[]}},
                 'strategy':{'gateway_mode':True,'objective':'Connect Alex with procurement'},
                 'constraints':[],'allowed_products':[],'evidence':[],'legacy_knowledge':{}}
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'),patch.object(
                INITIAL.DATABASE,'DB_PATH','/tmp/fictional-m689-test.sqlite'),patch.object(
                INITIAL.AIP,'provider_status',return_value={'configured':True,'enabled':True,'paused':False}
            ),patch.object(INITIAL.AIP,'generate_initial_outreach',side_effect=provider),patch.object(
                INITIAL,'_all_known_codes',return_value=[]),patch.object(
                LBC,'validate_customer_facing_text',return_value=[]),patch(
                'first_touch_subject_policy.cold_supplier_body_errors',return_value=[]):
            result=INITIAL.generate(self.c,'PROS-SYNTH',
                {'id':'CUS-B'}, {'email':'buyer@example.test'},'email',
                True,prepared_context=payload)
        self.assertEqual(len(context_seen),1)
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['sender_binding']['user_id'],'usr_b')
        self.assertEqual(result['sender_binding']['mailbox_account_id'],'MAIL-B')
        self.assertEqual(context_seen[0]['company_identity']['sender_name'],'Iris Synthetic')
        self.assertEqual(context_seen[0]['company_identity']['sender_email'],'iris@lanjingchemical.com')
        self.assertNotIn('Connect Alex',context_seen[0]['strategy']['objective'])
        self.assertEqual(payload['company_identity']['sender_name'],'Alex Li')
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_missing_personal_signature_holds_provider_before_request(self):
        self.c.execute("DELETE FROM email_account_signatures WHERE account_id='MAIL-B'")
        self.c.execute("""INSERT INTO tasks(id,customer_id,status,task_type,action,is_send,
            assigned_user_id) VALUES('TSK-B','CUS-B','open','no_reply_followup',
            'Fictional followup',1,'usr_b')""")
        with patch.object(FOLLOW.AIP,'generate_followup') as fake:
            with self.assertRaises(FOLLOW.EmailFollowupError):
                FOLLOW.generate_for_task(self.c,'TSK-B')
            fake.assert_not_called()

    def test_initial_provider_never_called_without_personal_signature(self):
        self.c.execute("DELETE FROM email_account_signatures WHERE account_id='MAIL-B'")
        prepared={"company_identity":dict(LBC.COMPANY),
                  "luoke_business_context":{"product_policy":{
                      "sellable_product_catalog":[]}},
                  "strategy":{"gateway_mode":False},
                  "constraints":[],"allowed_products":[],
                  "evidence":[],"legacy_knowledge":{}}
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'),patch.object(
                INITIAL.DATABASE,'DB_PATH','/tmp/fictional-m689-test.sqlite'),patch.object(
                INITIAL.AIP,'provider_status',
                return_value={"configured":True,"enabled":True,"paused":False}),patch.object(
                INITIAL.AIP,'generate_initial_outreach') as provider:
            result=INITIAL.generate(
                self.c,'PROS-SYNTH',{"id":"CUS-B"},
                {"email":"buyer@example.test"},"email",False,
                prepared_context=prepared)
            provider.assert_not_called()
        self.assertFalse(result['ok'])
        self.assertEqual(result['failure_kind'],'personal_mailbox_not_ready')
        self.assertEqual(result['provider_attempts'],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_native_alex_legacy_freeze_unchanged(self):
        self.c.execute("""INSERT INTO customers(id,name,owner_user_id)
            VALUES('CUS-A','Synthetic Alex Company','usr_alex')""")
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,status,
            approval_status,content_hash) VALUES('EML-A','CUS-A',
            'awaiting_approval','awaiting_approval','legacy-hash')""")
        # This test covers the pre-cutover Alex compatibility path, while
        # production's step5 marker intentionally makes Alex native.
        with patch.object(POLICY,'legacy_alex_retired',return_value=False):
            frozen=POLICY.freeze_new_draft(self.c,'EML-A')
        self.assertFalse(frozen['changed'])
        row=self.c.execute("""SELECT sales_owner_user_id,mailbox_account_id,
            content_hash FROM email_outbox WHERE id='EML-A'""").fetchone()
        self.assertEqual(row[:],(None,None,'legacy-hash'))

    def test_stale_provider_owner_snapshot_is_rejected_without_draft(self):
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'):
            result=WORK._create_email_draft(self.c,
                {'id':'CUS-B'},{'id':'CON-B','email':'buyer@example.test'},
                'TSK-FICTIONAL','PROS-SYNTH','initial',
                {'subject':'Supplier','body':'Fictional note',
                 'provider':{'mode':'codex'},
                 'sender_binding':{'user_id':'usr_alex','mailbox_account_id':'mail_alex_lanjing'}})
        self.assertEqual(result.get('blocked'),'personal_ai_sender_snapshot_stale')
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_native_worker_missing_sender_binding_blocks_before_insert(self):
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'):
            result=WORK._create_email_draft(
                self.c,{'id':'CUS-B'}, {'id':'CON-B','email':'buyer@example.test'},
                'TSK-FICTIONAL','PROS-SYNTH','initial',
                {'subject':'Fictional polymer supply','body':'Fictional buyer note',
                 'provider':{'mode':'codex'}})
        self.assertEqual(result['blocked'],'personal_ai_sender_snapshot_stale')
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_native_worker_preserves_original_sender_binding_and_review_only(self):
        sender=POLICY.ai_sender_context(self.c,'CUS-B')
        binding={k:sender[k] for k in ('user_id','mailbox_account_id','signature_hash')}
        draft={'subject':'Synthetic polymer additive supply',
               'body':'Dear Buyer,\\n\\nWe supply additives from China. Could you connect us with procurement?',
               'provider':{'mode':'codex','model':'fake-offline'},
               'sender_binding':binding}
        self.c.execute("""INSERT INTO tasks(id,customer_id,status,task_type,action,is_send)
            VALUES('TSK-FAKE','CUS-B','open','first_touch','Synthetic approval',0)""")
        with (patch.object(LBC,'PUBLIC_BRAND','lanjing'),
              patch.object(WORK.CLS,'automatic_outreach_guard',return_value={'allowed':True}),
              patch.object(WORK,'_safe_send_time',return_value={'send_at_beijing':'2026-11-12 14:00'}),
              patch.object(WORK.ABS,'check',return_value={'allowed':True}),
              patch.object(WORK,'_approval_reserve_check',return_value={'allowed':True})):

            result=WORK._create_email_draft(
                self.c,{'id':'CUS-B'},{'id':'CON-B','email':'buyer@example.test'},
                'TSK-FAKE','PROS-SYNTH','initial',draft)
        self.assertTrue(result['created'],result)
        row=dict(self.c.execute('SELECT * FROM email_outbox WHERE id=?',
                                (result['outbox_id'],)).fetchone())
        self.assertEqual(row['mailbox_account_id'],'MAIL-B')
        self.assertEqual(row['sales_owner_user_id'],'usr_b')
        self.assertEqual(json.loads(row['ai_metadata_json'])['sender_binding'],binding)
        self.assertIn('Iris Synthetic',row['body_text'])
        self.assertIn('Iris Synthetic',row['body_html'])
        self.assertEqual(row['content_hash'],EOS.compute_content_hash(row))
        self.assertEqual(row['status'],'awaiting_approval')
        self.assertIsNone(row['approved_at'])
        self.assertIsNone(row['sent_at'])

    def test_native_worker_signature_change_blocks_before_insert(self):
        original=POLICY.ai_sender_context(self.c,'CUS-B')
        binding={k:original[k] for k in ('user_id','mailbox_account_id','signature_hash')}
        self.c.execute("UPDATE email_account_signatures SET version=version+1 WHERE account_id='MAIL-B'")
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'):
            result=WORK._create_email_draft(
                self.c,{'id':'CUS-B'},{'id':'CON-B','email':'buyer@example.test'},
                'TSK-FICTIONAL','PROS-SYNTH','initial',
                {'subject':'Fictional supplier','body':'Fictional note',
                 'provider':{'mode':'codex'},'sender_binding':binding})
        self.assertEqual(result['blocked'],'personal_ai_mailbox_changed')
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_foreign_inbound_never_becomes_an_iris_reply(self):
        inbound={"id":"INB-FOREIGN","customer_id":"CUS-B",
                 "mailbox_account_id":"MAIL-ALEX",
                 "from_addr":"buyer@example.test",
                 "subject":"Re: Fictional","message_id":"<foreign@example.test>"}
        normalized={"risk_flags":[],"reply_body":"Thanks for the inquiry.",
                    "reply_subject":"Re: Fictional"}
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'):
            result=REPLY._create_reply_draft(
                self.c,inbound,normalized,enforce_approval_budget=False)
        self.assertIsNone(result)
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_native_followup_context_and_parent_never_borrow_alex_thread(self):
        for event_id,channel,direction,body in (
            ("EV-ALEX","email","out","ALEX_SECRET_CONTEXT"),
            ("EV-IRIS","email","out","IRIS_PRIOR_OUTBOUND"),
            ("EV-SHARED","other","in","Shared business fact"),
        ):
            self.c.execute("""INSERT INTO events(id,customer_id,channel,direction,
                  subject,body,occurred_at_bj,related_products)
                  VALUES(?,'CUS-B',?,?,'Re: Synthetic email',?,'2026-11-02 09:00:00','[]')""",
                  (event_id,channel,direction,body))
        for eid,event,account,owner,mid,body in (
            ("E-ALEX-PRIOR","EV-ALEX",None,"usr_alex",
             "<alex-sent@example.test>","ALEX_SECRET_CONTEXT"),
            ("E-IRIS-PRIOR","EV-IRIS","MAIL-B","usr_b",
             "<iris-sent@example.test>","IRIS_PRIOR_OUTBOUND"),
        ):
            self.c.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,
                  crm_event_id,mailbox_account_id,sales_owner_user_id,
                  smtp_message_id,to_addr,status,approval_status,subject,body_text)
                  VALUES(?,'CUS-B','CON-B',?,?,?,?,?,'sent','approved','Synthetic email',?)""",
                  (eid,event,account,owner,mid,"buyer@example.test",body))
        task={"customer_id":"CUS-B","task_type":"no_reply_followup",
              "action":"Email follow-up","note":"Synthetic test"}
        contact={"id":"CON-B","email":"buyer@example.test"}
        with patch.object(LBC,"PUBLIC_BRAND","lanjing"):
            history=REPLY._recent_history(self.c,"CUS-B",None,"MAIL-B")
            latest=FOLLOW._latest_outbound(self.c,"CUS-B","MAIL-B")
            memory=FOLLOW._followup_memory(
                self.c,task,history=history,focus_products=[],
                mailbox_account_id="MAIL-B")
            parent=FOLLOW._linked_outbound_thread_parent(self.c,task,contact)
            self.assertIsNotNone(parent)
            self.assertEqual(parent["message_id"],"<iris-sent@example.test>")
            self.assertEqual(parent["from_name"],"Iris Synthetic")
            self.assertEqual(parent["from_addr"],"iris@lanjingchemical.com")
            self.assertEqual(latest["id"],"EV-IRIS")
            self.assertEqual(memory["first_outbound"]["id"],"EV-IRIS")
            import json
            payload=json.dumps({"history":history,"latest":latest,"memory":memory,
                                "parent":parent},ensure_ascii=False)
            self.assertNotIn("ALEX_SECRET_CONTEXT",payload)
            self.assertIn("IRIS_PRIOR_OUTBOUND",payload)
            self.assertIn("Shared business fact",payload)
            # Even an explicit task source may not force Alex's Message-ID.
            task["event_id"]="EV-ALEX"
            self.assertIsNone(FOLLOW._linked_outbound_thread_parent(
                self.c,task,contact))
            # No Iris historical SMTP send means there is no safe parent.
            self.c.execute("UPDATE email_outbox SET status='cancelled' WHERE id='E-IRIS-PRIOR'")
            task.pop("event_id")
            self.assertIsNone(FOLLOW._linked_outbound_thread_parent(
                self.c,task,contact))

    def test_own_inbound_reply_freezes_original_thread_and_personal_signature(self):
        self.c.execute("""INSERT INTO email_inbound(
             id,imap_folder,imap_uidvalidity,imap_uid,references_json,to_json,
             cc_json,body_truncated,attachments_json,kind,match_status,
             customer_id,mailbox_account_id,message_id,from_addr,subject,body_text)
             VALUES('INB-B','INBOX','123','1','[]',
             '["iris@lanjingchemical.com"]','[]',0,'[]','reply','applied',
             'CUS-B','MAIL-B','<parent@example.test>','buyer@example.test',
             'Re: Supplier inquiry','Could you share the details?')""")
        inbound=dict(self.c.execute(
            "SELECT * FROM email_inbound WHERE id='INB-B'").fetchone())
        normalized={'risk_flags':[],'reply_body':'Thanks. Which exact grades do you need?',
                    'reply_subject':'Re: Supplier inquiry'}
        with patch.object(LBC,'PUBLIC_BRAND','lanjing'):
            email_id=REPLY._create_reply_draft(
                self.c,inbound,normalized,enforce_approval_budget=False)
        self.assertTrue(email_id)
        row=dict(self.c.execute(
            "SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone())
        self.assertEqual(row['mailbox_account_id'],'MAIL-B')
        self.assertEqual(row['sales_owner_user_id'],'usr_b')
        self.assertEqual(row['reply_to_inbound_id'],'INB-B')
        self.assertEqual(row['in_reply_to'],'<parent@example.test>')
        self.assertIn('Iris Synthetic',row['body_text'])
        self.assertIn('Iris Synthetic',row['body_html'])
        self.assertNotIn('Alex Li',row['body_text'])
        self.assertEqual(row['content_hash'],EOS.compute_content_hash(row))
        self.assertEqual(row['status'],'awaiting_approval')
        self.assertIsNone(row['approved_content_hash'])
