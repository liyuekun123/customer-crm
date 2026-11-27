"""Synthetic owner-scoped contact handoff, no real website or Provider calls."""
import os
import json
import tempfile
import unittest
from unittest import mock

import db
import prospect_contact_verify_v2_worker as CONTACT
import prospect_research_next_action_v2 as NEXT
import prospect_research_v2_worker as RESEARCH
import task_work_service as GENERAL
from importers import common as C


class ContactContinuationTests(unittest.TestCase):
    def setUp(self):
        f,self.path=tempfile.mkstemp(prefix='prospect-contact-v2-',suffix='.db')
        os.close(f)
        os.unlink(self.path)
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.c.execute(
            """INSERT INTO customers(id,name,source_primary,owner_user_id,domain)
              VALUES('CUS-SYN-CONTACT','Synthetic Processor','Prospect Discovery',
                     'usr_alex','synthetic.example')""")
        parent=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                          'CUS-SYN-CONTACT',action=RESEARCH.ACTION_PREFIX+'；合成')
        self.c.execute('UPDATE tasks SET task_type=?,processing_state=? WHERE id=?',
                       (RESEARCH.TASK_TYPE,'research_review',parent))
        self.parent=parent
        tid=C.add_task(self.c,db.IdGen(self.c,'tasks','TSK'),
                       'CUS-SYN-CONTACT',action=NEXT.CONTACT_ACTION,
                       due_date=db.now_str()[:10])
        self.c.execute(
            """UPDATE tasks SET task_type=?,processing_state='contact_due',
                 source_task_id=?,attempt_index=0 WHERE id=?""",
            (NEXT.CONTACT_TASK_TYPE,parent,tid))
        self.tid=tid
        self.c.commit()

    def tearDown(self):
        self.c.close()
        if os.path.exists(self.path):os.unlink(self.path)

    def execute(self, fn):
        with mock.patch.dict(os.environ,{'CRM_PROSPECT_AI_RESEARCH_V2':'1',
                  'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS':'CUS-SYN-CONTACT'}),\
             mock.patch.object(CONTACT.SCOPE,'active_company',return_value='LANJING'),\
             mock.patch.object(CONTACT,'get_conn',side_effect=lambda:db.get_conn(self.path)):
            return CONTACT.run_batch(owner_user_id='usr_alex',research_fn=fn)

    def test_contact_continuation_requires_owner_and_stays_outbound_free(self):
        self.assertEqual(CONTACT.preview(self.c,owner_user_id='usr_iris')['eligible'],0)
        self.assertEqual(CONTACT.preview(self.c,owner_user_id='usr_alex')['eligible'],1)
        task=dict(self.c.execute('SELECT * FROM tasks WHERE id=?',(self.tid,)).fetchone())
        self.assertEqual(GENERAL.classify_task(task)['inferred_task_type'],'human_only')
        with mock.patch.dict(os.environ,{'CRM_PROSPECT_AI_RESEARCH_V2':'0'}):
            self.assertEqual(CONTACT.run_batch(owner_user_id='usr_alex')['processed'],0)
        outcome=self.execute(lambda conn,cid:{'ok':True,'actionable_created_count':1})
        self.assertEqual(outcome['processed'],1)
        self.assertEqual(outcome['items'][0]['state'],'contact_review')
        self.assertEqual(self.c.execute('SELECT status FROM tasks WHERE id=?',
                                        (self.tid,)).fetchone()[0],'done')
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_type='human_review'"
        ).fetchone()[0],1)
        self.assertEqual(self.execute(lambda c,id:self.fail('duplicate contact call'))['processed'],0)
        self.assertEqual(self.c.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)

    def test_no_findings_are_bounded_and_exception_never_auto_replays(self):
        first=self.execute(lambda conn,cid:{'ok':True,'created_count':0})
        self.assertEqual(first['items'][0]['state'],'contact_retry_due')
        self.c.execute('UPDATE tasks SET due_date=? WHERE id=?',
                       (db.now_str()[:10],self.tid))
        self.c.commit()
        second=self.execute(lambda conn,cid:{'ok':True,'created_count':0})
        self.assertEqual(second['items'][0]['state'],'needs_human')
        self.assertEqual(self.execute(lambda conn,cid:self.fail('no retry'))['processed'],0)

    def test_error_result_uncertain_is_quarantined(self):
        outcome=self.execute(lambda conn,cid:(_ for _ in ()).throw(TimeoutError()))
        self.assertEqual(outcome['items'][0]['state'],'needs_human')
        self.c.execute('UPDATE tasks SET processing_state=?,updated_at=? WHERE id=?',
                       ('contact_running','2026-01-01 00:00:00',self.tid))
        self.assertEqual(CONTACT.quarantine_stale_running(self.c)['stale'],1)
        self.assertEqual(CONTACT.quarantine_stale_running(self.c,apply=True)['quarantined'],1)

    def test_verified_official_mailbox_requires_human_review_never_drafts(self):
        result=self.execute(lambda conn,cid:{
            'ok':True,'status':'verified_contact_found',
            'actionable_created_count':0,'created_count':0,
            'verified_official_contact_count':1})
        self.assertEqual(result['items'][0]['state'],'contact_review')
        self.assertEqual(self.c.execute(
            "SELECT count(*) FROM tasks WHERE task_type='human_review'"
        ).fetchone()[0],1)
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_bound_review_keeps_exact_candidate_contact_ids(self):
        outcome=self.execute(lambda conn,cid: {'ok':True,'actionable_email_route_count':1,
            'actionable_email_routes':[{'contact_id':'CON-SYN-1','email':'buyer@synthetic.example'}]})
        self.assertEqual(outcome['items'][0]['state'],'contact_review')
        r=self.c.execute("SELECT note,source_task_id FROM tasks WHERE task_type='human_review'").fetchone()
        self.assertEqual(r['source_task_id'],self.tid)
        self.assertEqual(json.loads(r['note'])['candidate_contact_ids'],['CON-SYN-1'])
        self.assertEqual(self.c.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_first_party_contact_url_is_navigation_only(self):
        with mock.patch.object(CONTACT.LEDGER,'read_verified',return_value=[
                {'dimension':'contact','source_url':'https://synthetic.example/team'},
                {'dimension':'business','source_url':'https://synthetic.example/products'}]),\
             mock.patch.object(CONTACT.CONTACTS,'research_customer_contacts',
                               return_value={'ok':True}) as research:
            self.assertEqual(CONTACT._research_with_existing_first_party_hints(
                self.c,'CUS-SYN-CONTACT'),{'ok':True})
            self.assertEqual(research.call_args.kwargs['official_page_hints'],
                             ['https://synthetic.example/team'])
            self.assertTrue(research.call_args.kwargs['allow_official_referral'])
            self.assertTrue(research.call_args.kwargs['deep_official_channel_recovery'])


if __name__=='__main__':unittest.main()
