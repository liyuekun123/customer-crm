"""Synthetic approval-only prospect handoff. Never contacts a live Provider."""
import os
import json
import tempfile
import unittest
from unittest import mock

import db
import prospect_first_touch_v2_worker as DRAFT
import prospect_research_next_action_v2 as NEXT
import prospect_research_v2_worker as BUSINESS
from importers import common as C


class FirstTouchHandoffTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix='prospect-draft-v2-',suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.c.execute(
            """INSERT INTO customers(id,name,source_primary,owner_user_id,
                  domain,excluded) VALUES('CUS-SYN-PROSPECT','Synthetic Business',
                  'Prospect Discovery','usr_alex','synthetic.example',0)""")
        parent=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                          'CUS-SYN-PROSPECT',action=BUSINESS.ACTION_PREFIX)
        self.c.execute(
            """UPDATE tasks SET task_type=?,processing_state='research_review'
               WHERE id=?""",(BUSINESS.TASK_TYPE,parent))
        contact_task=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                                'CUS-SYN-PROSPECT',action=NEXT.CONTACT_ACTION)
        self.c.execute(
            """UPDATE tasks SET task_type=?,processing_state='contact_review',
               status='done',source_task_id=? WHERE id=?""",
            (NEXT.CONTACT_TASK_TYPE,parent,contact_task))
        review=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                          'CUS-SYN-PROSPECT',action='人工核验联系人')
        self.c.execute(
            """UPDATE tasks SET task_type='human_review',status='open',
               source_task_id=? WHERE id=?""",(contact_task,review))
        self.review=review
        self.c.execute(
            """INSERT INTO contacts(id,customer_id,name,email,source,
                   verify_result,email_mx,verified_at,is_do_not_send)
               VALUES('CON-SYN-1','CUS-SYN-PROSPECT','S. Contact',
                      'person@synthetic.example',?,'通过',1,?,0)""",
            (DRAFT.LEGACY.SOURCE+'https://synthetic.example/contact',
             db.now_str()))
        self.c.commit()
        self.flags=mock.patch.dict(os.environ,{
            'CRM_PROSPECT_AI_RESEARCH_V2':'1',
            'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS':'CUS-SYN-PROSPECT'})
        self.flags.start()

    def tearDown(self):
        self.flags.stop()
        self.c.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def preview(self,owner='usr_alex'):
        with mock.patch.object(DRAFT.LEGACY,'_source_valid',return_value=True):
            return DRAFT.preview(self.c,owner_user_id=owner)

    def test_no_human_review_no_draft_and_wrong_owner(self):
        self.assertEqual(self.preview()['eligible'],0)
        self.c.execute('UPDATE tasks SET status=? WHERE id=?',('done',self.review))
        self.assertEqual(self.preview('usr_iris')['eligible'],0)
        self.assertEqual(self.preview()['eligible'],1)
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_unverified_or_suppressed_contact_is_rejected(self):
        self.c.execute('UPDATE tasks SET status=? WHERE id=?',('done',self.review))
        for field,value in (('email_mx',0),('verify_result','无MX'),
                            ('is_do_not_send',1)):
            self.c.execute('UPDATE contacts SET '+field+'=? WHERE id=?',
                           (value,'CON-SYN-1'))
            self.assertEqual(self.preview()['eligible'],0)
            self.c.execute('UPDATE contacts SET email_mx=1,verify_result=\'通过\','
                           'is_do_not_send=0 WHERE id=?',('CON-SYN-1',))

    def test_new_review_cannot_silently_switch_to_unreviewed_recipient(self):
        self.c.execute("UPDATE tasks SET status='done',note=? WHERE id=?",
                       (json.dumps({'candidate_contact_ids':['CON-OTHER']}),self.review))
        self.assertEqual(self.preview()['eligible'],0)
        self.c.execute("UPDATE tasks SET note=? WHERE id=?",
                       (json.dumps({'candidate_contact_ids':['CON-SYN-1']}),self.review))
        self.assertEqual(self.preview()['items'][0]['contact_id'],'CON-SYN-1')

    def test_existing_draft_prevents_duplicate_provider_request(self):
        self.c.execute('UPDATE tasks SET status=? WHERE id=?',('done',self.review))
        self.assertEqual(self.preview()['eligible'],1)
        tid=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                       'CUS-SYN-PROSPECT',action='待审批草稿')
        self.c.execute("""UPDATE tasks SET task_type='first_touch',
                         source_task_id=? WHERE id=?""",(self.review,tid))
        self.assertEqual(self.preview()['eligible'],0)

    def test_failed_provider_creates_one_human_blocker_never_retries_or_sends(self):
        self.c.execute('UPDATE tasks SET status=? WHERE id=?',('done',self.review))
        self.c.commit()
        verified=[{'dimension':d} for d in ('identity','business','category')]
        with mock.patch.object(DRAFT.SCOPE,'active_company',return_value='LANJING'),\
             mock.patch.object(DRAFT,'get_conn',side_effect=lambda:db.get_conn(self.path)),\
             mock.patch.object(DRAFT.FIRST,'_scope'),\
             mock.patch.object(DRAFT.FIRST,'_facts',
                               return_value=({'id':'CUS-SYN-PROSPECT'}, {'evidence':[]})),\
             mock.patch.object(DRAFT.FIRST,'_restriction_errors',return_value=[]),\
             mock.patch.object(DRAFT.LEGACY,'_source_valid',return_value=True),\
             mock.patch.object(DRAFT.LEDGER,'read_verified',return_value=verified):
            result=DRAFT.run_batch(owner_user_id='usr_alex',
                                   copy_fn=lambda *args,**kwargs:
                                   (None,None,'provider_unavailable'))
            self.assertEqual(result['processed'],1)
            self.assertEqual(result['items'][0]['blocked'],'ValueError')
            result_again=DRAFT.run_batch(owner_user_id='usr_alex',
                                         copy_fn=lambda *args,**kwargs:
                                         self.fail('duplicated Provider call'))
            self.assertEqual(result_again['processed'],0)
        self.assertEqual(self.c.execute(
            "SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.c.execute(
            "SELECT processing_state FROM tasks WHERE task_type='first_touch'"
        ).fetchone()[0],'needs_human')

    def test_stale_provider_draft_is_quarantined_without_retry(self):
        tid=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                       'CUS-SYN-PROSPECT',action='合成 Provider 中断')
        self.c.execute(
            """UPDATE tasks SET task_type='first_touch',
               processing_state='prospect_draft_running',
               updated_at='2026-01-01 00:00:00' WHERE id=?""",(tid,))
        self.assertEqual(DRAFT.quarantine_stale(self.c)['quarantined'],1)
        self.assertEqual(DRAFT.quarantine_stale(self.c)['quarantined'],0)
        self.assertEqual(self.c.execute('SELECT processing_state FROM tasks WHERE id=?',
                                        (tid,)).fetchone()[0],'needs_human')

    def test_successful_mock_copy_enters_existing_human_approval_queue_only(self):
        self.c.execute('UPDATE tasks SET status=? WHERE id=?',('done',self.review))
        self.c.commit()
        verified=[{'dimension':d} for d in ('identity','business','category')]
        def fake_constructor(conn, customer, contact, task_id, candidate_id,
                             state, draft, **kwargs):
            self.assertEqual(draft['metadata']['human_approval_required'],True)
            self.assertEqual(kwargs['actor'],'prospect_human_review_v2')
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,contact_id,task_id,
                     status,to_addr,subject,body_text,content_hash)
                   VALUES('EML-SYN-V2',?,?,?,'awaiting_approval',?,?,?,'synthetic-hash')""",
                (customer['id'],contact['id'],task_id,contact['email'],
                 draft['subject'],draft['body']))
            return {'created':True,'outbox_id':'EML-SYN-V2'}
        with mock.patch.object(DRAFT.SCOPE,'active_company',return_value='LANJING'),\
             mock.patch.object(DRAFT,'get_conn',side_effect=lambda:db.get_conn(self.path)),\
             mock.patch.object(DRAFT.FIRST,'_scope'),\
             mock.patch.object(DRAFT.FIRST,'_facts',
                               return_value=({'id':'CUS-SYN-PROSPECT'}, {'evidence':[]})),\
             mock.patch.object(DRAFT.FIRST,'_restriction_errors',return_value=[]),\
             mock.patch.object(DRAFT.FIRST,'copy_errors',return_value=[]),\
             mock.patch.object(DRAFT.FIRST,'approval_errors',return_value=[]),\
             mock.patch.object(DRAFT.LEGACY,'_source_valid',return_value=True),\
             mock.patch.object(DRAFT.LEDGER,'read_verified',return_value=verified),\
             mock.patch.object(DRAFT.AIP,'provider_status',
                               return_value={'mode':'http','effective_model':'synthetic'}),\
             mock.patch.object(DRAFT.AWS,'_create_email_draft',
                               side_effect=fake_constructor),\
             mock.patch.object(DRAFT.EOS,'outbound_closing_errors',return_value=[]),\
             mock.patch.object(DRAFT.EOS,'compute_content_hash',
                               return_value='synthetic-hash'):
            result=DRAFT.run_batch(owner_user_id='usr_alex',
                copy_fn=lambda *args,**kwargs:
                ('Relevant additive supply','Hello Synthetic team,','ai_provider'))
            self.assertEqual(result['items'][0]['outbox_id'],'EML-SYN-V2')
            self.assertFalse(result['approved'])
            self.assertFalse(result['sent'])
            self.assertEqual(DRAFT.run_batch(
                owner_user_id='usr_alex',copy_fn=lambda *a,**k:
                self.fail('duplicate provider request'))['processed'],0)
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-SYN-V2'"
        ).fetchone()[0],'awaiting_approval')


    def test_quota_refusal_reuses_same_task_without_failure_or_duplicate(self):
        self.c.execute('UPDATE tasks SET status=? WHERE id=?',('done',self.review))
        self.c.commit()
        verified=[{'dimension':d} for d in ('identity','business','category')]
        def fake_constructor(conn, customer, contact, task_id, candidate_id,
                             state, draft, **kwargs):
            self.assertEqual(draft['metadata']['human_approval_required'],True)
            self.assertEqual(kwargs['actor'],'prospect_human_review_v2')
            conn.execute(
                """INSERT INTO email_outbox(id,customer_id,contact_id,task_id,
                     status,to_addr,subject,body_text,content_hash)
                   VALUES('EML-SYN-V2',?,?,?,'awaiting_approval',?,?,?,'synthetic-hash')""",
                (customer['id'],contact['id'],task_id,contact['email'],
                 draft['subject'],draft['body']))
            return {'created':True,'outbox_id':'EML-SYN-V2'}
        with mock.patch.object(DRAFT.SCOPE,'active_company',return_value='LANJING'),\
             mock.patch.object(DRAFT,'get_conn',side_effect=lambda:db.get_conn(self.path)),\
             mock.patch.object(DRAFT.FIRST,'_scope'),\
             mock.patch.object(DRAFT.FIRST,'_facts',
                               return_value=({'id':'CUS-SYN-PROSPECT'}, {'evidence':[]})),\
             mock.patch.object(DRAFT.FIRST,'_restriction_errors',return_value=[]),\
             mock.patch.object(DRAFT.FIRST,'copy_errors',return_value=[]),\
             mock.patch.object(DRAFT.FIRST,'approval_errors',return_value=[]),\
             mock.patch.object(DRAFT.LEGACY,'_source_valid',return_value=True),\
             mock.patch.object(DRAFT.LEDGER,'read_verified',return_value=verified),\
             mock.patch.object(DRAFT.AIP,'provider_status',
                               return_value={'mode':'http','effective_model':'synthetic'}),\
             mock.patch.object(DRAFT.AWS,'_create_email_draft',
                               side_effect=fake_constructor),\
             mock.patch.object(DRAFT.EOS,'outbound_closing_errors',return_value=[]),\
             mock.patch.object(DRAFT.EOS,'compute_content_hash',
                               return_value='synthetic-hash'):
            waiting=DRAFT.run_batch(owner_user_id='usr_alex',
                copy_fn=lambda *a,**k:(None,None,'provider_quota_wait'))
            task_id=waiting['items'][0]['task_id']
            self.assertEqual(waiting['items'][0]['blocked'],'provider_quota_wait')
            self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE id=?",(task_id,)).fetchone()[0],'prospect_quota_wait')
            self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(self.preview()['items'][0]['resume_task_id'],task_id)
            result=DRAFT.run_batch(owner_user_id='usr_alex',
                copy_fn=lambda *args,**kwargs:
                ('Relevant additive supply','Hello Synthetic team,','ai_provider'))
            self.assertEqual(result['items'][0]['outbox_id'],'EML-SYN-V2')
            self.assertEqual(result['items'][0]['task_id'],task_id)
            self.assertFalse(result['approved'])
            self.assertFalse(result['sent'])
            self.assertEqual(DRAFT.run_batch(
                owner_user_id='usr_alex',copy_fn=lambda *a,**k:
                self.fail('duplicate provider request'))['processed'],0)
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-SYN-V2'"
        ).fetchone()[0],'awaiting_approval')

    def test_scoped_draft_rechecks_and_rolls_back_on_revocation_or_wrong_mailbox(self):
        from mailbox_health_scope import ScopeRevoked
        from contextlib import ExitStack
        self.c.execute("UPDATE tasks SET status='done' WHERE id=?",(self.review,))
        self.c.commit()
        self.c.execute("INSERT INTO channel_accounts(id,company_id,channel,address_normalized,verification_status,enabled) VALUES('mail-fixture','LANJING','email','draft@example.invalid','verified',1)")
        self.c.execute("INSERT INTO channel_accounts(id,company_id,channel,address_normalized,verification_status,enabled) VALUES('wrong-mailbox','LANJING','email','other@example.invalid','verified',1)")
        self.c.commit()
        sender={"user_id":"usr_alex","mailbox_account_id":"mail-fixture","signature_hash":"fixture"}
        scope=mock.Mock(owner="usr_alex",account="mail-fixture")
        scope.require.return_value=sender
        def copy_fn(*a,**kw):
            kw["rejection_info"]["sender_binding"]=sender
            return "Fixture subject","Fixture body","ai_provider"
        destination=["wrong-mailbox"]
        def fake_constructor(conn,customer,contact,task_id,candidate_id,state,draft,**kwargs):
            conn.execute("""INSERT INTO email_outbox(id,customer_id,contact_id,task_id,status,approval_status,
                    sales_owner_user_id,mailbox_account_id,to_addr,subject,body_text,content_hash)
                VALUES('EML-SCOPED',?,?,?,'awaiting_approval','awaiting_approval',
                    'usr_alex',?,?,?,?,'synthetic-hash')""",
                (customer['id'],contact['id'],task_id,destination[0],contact['email'],draft['subject'],draft['body']))
            return {"created":True,"outbox_id":"EML-SCOPED"}
        with ExitStack() as stack:
            for obj,key,val in ((DRAFT.SCOPE,"active_company","LANJING"),
                    (DRAFT.FIRST,"_scope",None),(DRAFT.FIRST,"_facts",({"id":"CUS-SYN-PROSPECT"},{})),
                    (DRAFT.FIRST,"_restriction_errors",[]),(DRAFT.FIRST,"copy_errors",[]),
                    (DRAFT.FIRST,"approval_errors",[]),(DRAFT.LEGACY,"_source_valid",True),
                    (DRAFT.LEDGER,"read_verified",[{"dimension":d} for d in ("identity","business","category")]),
                    (DRAFT.AIP,"provider_status",{"mode":"http","effective_model":"fixture"}),
                    (DRAFT.EOS,"outbound_closing_errors",[]),(DRAFT.EOS,"compute_content_hash","synthetic-hash")):
                stack.enter_context(mock.patch.object(obj,key,return_value=val))
            stack.enter_context(mock.patch.object(DRAFT,"get_conn",side_effect=lambda:db.get_conn(self.path)))
            constructor=stack.enter_context(mock.patch.object(DRAFT.AWS,"_create_email_draft",side_effect=fake_constructor))
            scope.require.side_effect=ScopeRevoked("before claim")
            copied=mock.Mock(side_effect=copy_fn)
            blocked=DRAFT.run_batch(owner_user_id="usr_alex",copy_fn=copied,mailbox_scope=scope)
            self.assertEqual(blocked["items"][0]["blocked"],"mailbox_scope_revoked_before_claim")
            copied.assert_not_called()
            self.assertEqual(self.c.execute("SELECT count(*) FROM tasks WHERE task_type='first_touch'").fetchone()[0],0)
            scope.require.side_effect=[sender,sender,ScopeRevoked("after provider")]
            blocked=DRAFT.run_batch(owner_user_id="usr_alex",copy_fn=copied,mailbox_scope=scope)
            self.assertEqual(blocked["items"][0]["blocked"],"mailbox_scope_revoked")
            copied.assert_called_once();constructor.assert_not_called()
            self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            # Reset synthetic test fixture only, then prove wrong account output
            # rolls back the actual INSERT made by the mocked constructor.
            self.c.execute("DELETE FROM tasks WHERE task_type='first_touch'");self.c.commit()
            scope.require.side_effect=None;scope.require.return_value=sender
            blocked=DRAFT.run_batch(owner_user_id="usr_alex",copy_fn=copied,mailbox_scope=scope)
            self.assertEqual(blocked["items"][0]["blocked"],"mailbox_scope_revoked")
            self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE task_type='first_touch'").fetchone()[0],"needs_human")
            self.c.execute("DELETE FROM tasks WHERE task_type='first_touch'");self.c.commit()
            destination[0]="mail-fixture"
            success=DRAFT.run_batch(owner_user_id="usr_alex",copy_fn=copied,mailbox_scope=scope)
            self.assertEqual(success["items"][0]["outbox_id"],"EML-SCOPED")
            self.assertEqual(tuple(self.c.execute("SELECT sales_owner_user_id,mailbox_account_id,status FROM email_outbox").fetchone()),
                             ("usr_alex","mail-fixture","awaiting_approval"))
            self.assertFalse(success["approved"]);self.assertFalse(success["sent"])


if __name__=='__main__':
    unittest.main()
