"""Synthetic-only tests for evidence attribution and commercial handoff."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import db
import prospect_research_ledger_v2 as LEDGER
import prospect_research_next_action_v2 as ACTION
import prospect_research_v2_worker as WORKER
from importers import common as C


class LedgerAndNextActionTests(unittest.TestCase):
    def setUp(self):
        fd, self.path=tempfile.mkstemp(prefix='prospect-ledger-v2-',suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,source_primary,domain)
                 VALUES('CUS-SYN','Synthetic Compound Processor','Prospect Discovery',
                        'example.org')""")
        self.conn.execute(
            """INSERT INTO prospect_candidates(id,company_name,crm_customer_id)
                 VALUES('PC-SYN','Synthetic Compound Processor','CUS-SYN')""")
        self.tid=C.add_task(self.conn,db.IdGen(self.conn,'tasks','TSK'),
                            'CUS-SYN',action=WORKER.ACTION_PREFIX+'；合成')
        self.conn.execute(
            "UPDATE tasks SET task_type=?,processing_state='research_running' WHERE id=?",
            (WORKER.TASK_TYPE,self.tid))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path): os.unlink(self.path)

    def evidence(self):
        return [
            {'dimension':d,'claim':d+' verified source text',
             'source_url':'https://example.org/'+d,
             'excerpt':f'Synthetic primary company statement about {d} goods.',
             'verification':LEDGER.VERIFICATION}
            for d in ('identity','business','category')
        ]

    def test_verified_sources_are_deduped_and_attributed_to_exact_customer(self):
        first=LEDGER.append_verified(self.conn,'CUS-SYN',self.evidence())
        second=LEDGER.append_verified(self.conn,'CUS-SYN',self.evidence())
        self.assertEqual(first['inserted'],3)
        self.assertEqual(second['inserted'],0)
        self.assertEqual(second['duplicates'],3)
        self.assertEqual(len(LEDGER.read_verified(self.conn,'CUS-SYN')),3)
        metadata=json.loads(self.conn.execute(
            'SELECT metadata_json FROM prospect_evidence LIMIT 1').fetchone()[0])
        self.assertFalse(metadata['buyer_purchase_proven'])
        self.assertFalse(metadata['contact_current_role_proven'])
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM contacts').fetchone()[0],0)

    def test_unverified_or_cross_company_evidence_never_promoted(self):
        weak=[dict(self.evidence()[0],verification='model_claim')]
        self.assertEqual(LEDGER.append_verified(self.conn,'CUS-SYN',weak)['inserted'],0)
        self.assertFalse(LEDGER.append_verified(self.conn,'CUS-FOREIGN',self.evidence())['linked'])
        self.conn.execute(
            "INSERT INTO prospect_candidates(id,company_name,crm_customer_id)"
            " VALUES('PC-ALIAS','Uncertain Duplicate','CUS-SYN')")
        self.assertFalse(LEDGER.append_verified(self.conn,'CUS-SYN',self.evidence())['linked'])

    def test_secondary_public_quote_is_separate_from_primary_business_proof(self):
        secondary=[dict(self.evidence()[0],
            source_url='https://trade-association.example/member',
            verification=LEDGER.SECONDARY_VERIFICATION)]
        out=LEDGER.append_verified(self.conn,'CUS-SYN',secondary,secondary=True)
        self.assertEqual(out['inserted'],1)
        self.assertEqual(LEDGER.read_verified(self.conn,'CUS-SYN'),[])
        self.assertEqual(len(LEDGER.read_secondary(self.conn,'CUS-SYN')),1)

    def test_chinese_dimension_aliases_are_canonical_and_auditable(self):
        aliases=['主体识别','业务模式','添加剂类别机会']
        rows=[dict(row,dimension=alias)
              for row,alias in zip(self.evidence(),aliases)]
        ambiguous=dict(self.evidence()[0],dimension='主体与商业模式',
                       source_url='https://example.org/ambiguous')
        out=LEDGER.append_verified(self.conn,'CUS-SYN',rows+[ambiguous])
        self.assertEqual(out['inserted'],3)
        self.assertEqual(len(out['rejected_dimensions']),1)
        self.assertEqual(out['rejected_dimensions'][0]['reason'],
                         'unknown_or_ambiguous_dimension')
        self.assertEqual({x['dimension'] for x in LEDGER.read_verified(
            self.conn,'CUS-SYN')},{'identity','business','category'})
        meta=json.loads(self.conn.execute(
            "SELECT metadata_json FROM prospect_evidence WHERE source_url="
            "'https://example.org/identity'").fetchone()[0])
        self.assertEqual(meta['source_dimension'],'主体识别')

    def test_chinese_verified_quotes_drive_next_action_without_new_search(self):
        item={'task_id':self.tid,'customer_id':'CUS-SYN','attempt_index':0}
        aliases=['主体识别','业务模式','添加剂类别机会']
        verified=[dict(row,dimension=alias)
                  for row,alias in zip(self.evidence(),aliases)]
        out=WORKER._persist(
            self.conn,item,{'buyer_fit_assessment':'likely_fit'},
            verification={'verified':verified})
        self.assertEqual(out['state'],'research_review')
        self.assertEqual(out['ledger']['inserted'],3)
        self.assertTrue(out['handoff']['created'])
        note=json.loads(self.conn.execute(
            'SELECT note FROM tasks WHERE id=?',(self.tid,)).fetchone()[0])
        self.assertEqual({x['dimension'] for x in
                          note['verified_first_party_evidence']},
                         {'identity','business','category'})

    def test_saved_quote_replay_requires_separate_flag_and_is_idempotent(self):
        aliases=['主体识别','业务模式','添加剂类别机会']
        saved=[dict(row,dimension=alias)
               for row,alias in zip(self.evidence(),aliases)]
        note={'version':WORKER.VERSION,
              'verified_first_party_evidence':saved,
              'buyer_fit_hypothesis':'likely_fit',
              'ledger':{'linked':True,'inserted':0}}
        self.conn.execute(
            """UPDATE tasks SET note=?,attempt_index=1,
               processing_state='research_retry_due' WHERE id=?""",
            (json.dumps(note,ensure_ascii=False),self.tid))
        flags={WORKER.FLAG:'1',WORKER.COHORT_FLAG:'CUS-SYN',
               WORKER.ROLLOUT_FLAG:'',WORKER.QUALITY_GATE_FLAG:'0',
               WORKER.SAVED_REPLAY_FLAG:'0'}
        with patch.dict(os.environ,flags):
            blocked=WORKER.reconcile_saved_evidence(
                self.conn,owner_user_id='usr_alex',limit=1,apply=True)
            self.assertEqual(blocked['reason'],'saved_replay_not_authorized')
            self.assertEqual(self.conn.execute(
                'SELECT COUNT(*) FROM prospect_evidence').fetchone()[0],0)
            flags[WORKER.SAVED_REPLAY_FLAG]='1'
            with patch.dict(os.environ,flags):
                # Synthetic fixture has no owner until explicitly assigned.
                self.conn.execute(
                    "UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-SYN'")
                preview=WORKER.reconcile_saved_evidence(
                    self.conn,owner_user_id='usr_alex',limit=1,apply=False)
                self.assertEqual(preview['would_insert_or_dedupe'],3)
                first=WORKER.reconcile_saved_evidence(
                    self.conn,owner_user_id='usr_alex',limit=1,apply=True)
                second=WORKER.reconcile_saved_evidence(
                    self.conn,owner_user_id='usr_alex',limit=1,apply=True)
        self.assertEqual(first['inserted'],3)
        self.assertEqual(first['next_actions_created'],1)
        self.assertEqual(second['processed'],0)
        self.assertEqual(len(LEDGER.read_verified(self.conn,'CUS-SYN')),3)
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)

    def test_saved_replay_does_not_leave_incomplete_research_in_review(self):
        saved=self.evidence()[:2]
        self.conn.execute(
            """UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-SYN'""")
        self.conn.execute(
            """UPDATE tasks SET note=?,attempt_index=1,
               processing_state='research_review' WHERE id=?""",
            (json.dumps({'version':WORKER.VERSION,
                         'verified_first_party_evidence':saved,
                         'buyer_fit_hypothesis':'uncertain'}),self.tid))
        flags={WORKER.FLAG:'1',WORKER.COHORT_FLAG:'CUS-SYN',
               WORKER.ROLLOUT_FLAG:'',WORKER.QUALITY_GATE_FLAG:'0',
               WORKER.SAVED_REPLAY_FLAG:'1'}
        with patch.dict(os.environ,flags):
            applied=WORKER.reconcile_saved_evidence(
                self.conn,owner_user_id='usr_alex',limit=1,apply=True)
        self.assertEqual(applied['processed'],1)
        self.assertEqual(self.conn.execute(
            'SELECT processing_state FROM tasks WHERE id=?',
            (self.tid,)).fetchone()[0],'research_retry_due')
        self.assertEqual(self.conn.execute(
            'SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_previous_false_review_is_repaired_once_without_provider(self):
        LEDGER.append_verified(self.conn,'CUS-SYN',self.evidence()[:2])
        self.conn.execute(
            """UPDATE customers SET owner_user_id='usr_alex' WHERE id='CUS-SYN'""")
        note={'version':WORKER.VERSION,
              'saved_evidence_replay_v2':{'provider_calls':0},
              'next_action_handoff':{'created':False,
                                     'reason':'core_evidence_incomplete'}}
        self.conn.execute(
            """UPDATE tasks SET note=?,attempt_index=1,
               processing_state='research_review' WHERE id=?""",
            (json.dumps(note),self.tid))
        flags={WORKER.FLAG:'1',WORKER.COHORT_FLAG:'CUS-SYN',
               WORKER.ROLLOUT_FLAG:'',WORKER.QUALITY_GATE_FLAG:'0'}
        with patch.dict(os.environ,flags):
            preview=WORKER.reconcile_replayed_review_gaps(
                self.conn,owner_user_id='usr_alex',apply=False)
            self.assertEqual(preview['processed'],1)
            self.assertEqual(self.conn.execute(
                'SELECT processing_state FROM tasks WHERE id=?',
                (self.tid,)).fetchone()[0],'research_review')
            denied=WORKER.reconcile_replayed_review_gaps(
                self.conn,owner_user_id='usr_iris',apply=True)
            self.assertEqual(denied['processed'],0)
            repaired=WORKER.reconcile_replayed_review_gaps(
                self.conn,owner_user_id='usr_alex',apply=True)
            again=WORKER.reconcile_replayed_review_gaps(
                self.conn,owner_user_id='usr_alex',apply=True)
        self.assertEqual(repaired['processed'],1)
        self.assertEqual(repaired['items'][0]['next_state'],'research_retry_due')
        self.assertEqual(again['processed'],0)
        self.assertEqual(self.conn.execute(
            'SELECT processing_state FROM tasks WHERE id=?',
            (self.tid,)).fetchone()[0],'research_retry_due')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM email_outbox').fetchone()[0],0)

    def test_ready_research_creates_one_internal_contact_task_never_outbound(self):
        item={'task_id':self.tid,'customer_id':'CUS-SYN','attempt_index':0}
        result={'buyer_fit_assessment':'likely_fit',
                'commercial_hypothesis':'Possible category fit, no purchase proof',
                'next_action':'Find public purchasing channel','evidence':[]}
        first=WORKER._persist(self.conn,item,result,
                              verification={'verified':self.evidence(),'rejected':[]})
        self.assertEqual(first['state'],'research_review')
        self.assertTrue(first['handoff']['created'])
        self.assertEqual(first['handoff']['type'],ACTION.CONTACT_TASK_TYPE)
        self.assertEqual(self.conn.execute(
            'SELECT COUNT(*) FROM tasks WHERE task_type=?',
            (ACTION.CONTACT_TASK_TYPE,)).fetchone()[0],1)
        second=ACTION.enqueue(self.conn,customer_id='CUS-SYN',source_task_id=self.tid,
                              verified=self.evidence(),buyer_fit_assessment='likely_fit',
                              ledger_linked=True)
        self.assertFalse(second['created'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0],0)

    def test_no_fit_is_human_review_not_silent_stop_or_dnc(self):
        item={'task_id':self.tid,'customer_id':'CUS-SYN','attempt_index':0}
        out=WORKER._persist(self.conn,item,{'buyer_fit_assessment':'not_fit'},
                            verification={'verified':self.evidence(),'rejected':[]})
        self.assertEqual(out['handoff']['type'],'human_review')
        self.assertEqual(self.conn.execute(
            "SELECT excluded FROM customers WHERE id='CUS-SYN'").fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_type='human_review'").fetchone()[0],1)

    def test_repeated_zero_value_stops_without_looping(self):
        item={'task_id':self.tid,'customer_id':'CUS-SYN','attempt_index':0}
        first=WORKER._persist(self.conn,item,{},failure='ProviderTimeout')
        self.assertEqual(first['state'],'research_retry_due')
        item['attempt_index']=1
        second=WORKER._persist(self.conn,item,{},failure='ProviderTimeout')
        self.assertEqual(second['state'],'needs_human')
        self.assertEqual(second['zero_value_streak'],2)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0],0)


if __name__=='__main__': unittest.main()
