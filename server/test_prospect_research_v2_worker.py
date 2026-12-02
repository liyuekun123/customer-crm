import os
import datetime as dt
import tempfile
import unittest
from unittest import mock

import db
import prospect_research_v2_worker as WORKER
import task_work_service as GENERAL
from importers import common as C


class OwnerResearchWorkerTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix='research-v2-owner-', suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute(
            """INSERT INTO customers(id,name,status,source_primary,owner_user_id,
                        domain,created_at,updated_at)
               VALUES('CUS-V2','Synthetic Polymer Buyer','待背调',
                      'Prospect Discovery','usr_alex','example.org',?,?)""",
            (db.now_str(), db.now_str()),
        )
        tid = C.add_task(self.conn, db.IdGen(self.conn, 'tasks', 'TSK'),
                         'CUS-V2', action=WORKER.ACTION_PREFIX+'；只读研究',
                         due_date=db.now_str()[:10])
        self.conn.execute(
            "UPDATE tasks SET task_type=?,processing_state='research_due' WHERE id=?",
            (WORKER.TASK_TYPE, tid),
        )
        self.conn.commit()
        self.tid = tid

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_legacy_worker_does_not_treat_v2_task_as_contact_research(self):
        task = dict(self.conn.execute('SELECT * FROM tasks WHERE id=?', (self.tid,)).fetchone())
        self.assertEqual(GENERAL.classify_task(task)['inferred_task_type'], 'human_only')

    def test_quality_canary_allowlist_fails_closed_before_15_case_review(self):
        with mock.patch.dict(os.environ,{WORKER.FLAG:'1',WORKER.COHORT_FLAG:'',
                    WORKER.ROLLOUT_FLAG:'canary',WORKER.QUALITY_GATE_FLAG:'0'}):
            self.assertFalse(WORKER._enabled())
            self.assertEqual(WORKER.run_batch(owner_user_id='usr_alex')['processed'],0)
        with mock.patch.dict(os.environ,{WORKER.FLAG:'1',
                    WORKER.COHORT_FLAG:'CUS-OTHER',WORKER.ROLLOUT_FLAG:'canary',
                    WORKER.QUALITY_GATE_FLAG:'0'}):
            self.assertTrue(WORKER._enabled())
            self.assertFalse(WORKER.preview(self.conn,owner_user_id='usr_alex')['eligible'])
            self.assertEqual(WORKER.eligible_owners(self.conn),[])
        with mock.patch.dict(os.environ,{WORKER.FLAG:'1',
                    WORKER.COHORT_FLAG:','.join(f'CUS-{i:04d}' for i in range(16)),
                    WORKER.ROLLOUT_FLAG:'canary',WORKER.QUALITY_GATE_FLAG:'0'}):
            self.assertFalse(WORKER._enabled())
        with mock.patch.dict(os.environ,{WORKER.FLAG:'1',WORKER.COHORT_FLAG:'',
                    WORKER.ROLLOUT_FLAG:'expanded',WORKER.QUALITY_GATE_FLAG:'1'}):
            self.assertFalse(WORKER._enabled())
            import prospect_research_acceptance_v3 as ACCEPTANCE
            with mock.patch.object(ACCEPTANCE,'rollout_report_valid',return_value=True):
                self.assertTrue(WORKER._enabled())
                self.assertEqual(WORKER.eligible_owners(self.conn),['usr_alex'])

    def test_stale_running_is_quarantined_without_automatic_provider_retry(self):
        self.conn.execute(
            "UPDATE tasks SET processing_state='research_running',"
            "updated_at='2026-01-01 00:00:00' WHERE id=?", (self.tid,))
        self.assertEqual(WORKER.quarantine_stale_running(self.conn)['eligible'], 1)
        self.assertEqual(self.conn.execute(
            'SELECT processing_state FROM tasks WHERE id=?',(self.tid,)
        ).fetchone()[0], 'research_running')
        out = WORKER.quarantine_stale_running(self.conn, apply=True)
        self.assertEqual(out['quarantined'], 1)
        self.assertFalse(out['auto_retry'])
        self.assertEqual(self.conn.execute(
            'SELECT processing_state FROM tasks WHERE id=?',(self.tid,)
        ).fetchone()[0], 'needs_human')

    def test_uncertain_external_attempt_needs_human_without_replay(self):
        import email_ai_provider as A
        provider=mock.Mock(side_effect=A.ProviderResultUncertain("synthetic unverified result"))
        with mock.patch.dict(os.environ,{WORKER.FLAG:"1",WORKER.COHORT_FLAG:"CUS-V2"}), \
             mock.patch.object(WORKER.SCOPE,"active_company",return_value="LANJING"), \
             mock.patch.object(WORKER,"get_conn",side_effect=lambda:db.get_conn(self.path)):
            result=WORKER.run_batch(owner_user_id="usr_alex",provider=provider)
            self.assertEqual(result["items"][0]["status"],"result_uncertain_needs_human",result)
            self.assertEqual(WORKER.run_batch(owner_user_id="usr_alex",provider=provider)["processed"],0)
        provider.assert_called_once()
        row=self.conn.execute("SELECT processing_state FROM tasks WHERE id=?",(self.tid,)).fetchone()
        self.assertEqual(row[0],"needs_human")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_priority_is_bounded_by_overdue_fairness(self):
        today=db.now_str()[:10]
        oldest=(dt.datetime.fromisoformat(today)-dt.timedelta(days=5)).date().isoformat()
        self.conn.execute('UPDATE tasks SET due_date=?,priority=? WHERE id=?',
                          (today,'P0',self.tid))
        self.conn.execute(
            """INSERT INTO customers(id,name,source_primary,owner_user_id)
               VALUES('CUS-OLD','Old Synthetic','Prospect Discovery','usr_alex')""")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,task_type,action,due_date,status,
                                 processing_state,priority,attempt_index)
               VALUES('TSK-OLD','CUS-OLD',?,? ,?,'open','research_due','P2',0)""",
            (WORKER.TASK_TYPE,WORKER.ACTION_PREFIX+'；合成',oldest))
        items=WORKER.preview(self.conn,owner_user_id='usr_alex',limit=3)['items']
        self.assertEqual(items[0]['task_id'],'TSK-OLD')
        self.conn.execute("UPDATE tasks SET due_date=? WHERE id='TSK-OLD'",(today,))
        items=WORKER.preview(self.conn,owner_user_id='usr_alex',limit=3)['items']
        self.assertEqual(items[0]['task_id'],self.tid)

    def test_owner_scope_disabled_by_default_and_canary_stores_unverified_leads(self):
        with mock.patch.dict(os.environ, {WORKER.FLAG: '0'}):
            self.assertEqual(WORKER.run_batch(owner_user_id='usr_alex')['processed'], 0)
        with mock.patch.dict(os.environ, {WORKER.FLAG: '1',
                                         WORKER.COHORT_FLAG:'CUS-V2'}), mock.patch.object(
                WORKER.SCOPE, 'active_company', return_value='LANJING'), mock.patch.object(
                WORKER, 'get_conn', side_effect=lambda: db.get_conn(self.path)):
            self.assertEqual(WORKER.preview(self.conn, owner_user_id='usr_iris')['eligible'], 0)
            self.assertEqual(WORKER.preview(self.conn, owner_user_id='usr_alex')['eligible'], 1)
            out = WORKER.run_batch(owner_user_id='usr_alex', verifier=lambda domain, rows: {
                'verified':[], 'rejected':[], 'verified_count':0}, provider=lambda ctx: {
                'business_model': 'Synthetic downstream polymer processor',
                'commercial_hypothesis': 'Possible polymer additive user, not proven buyer',
                'next_action': 'Verify actual applications and procurement channel',
                'evidence': [{'dimension': 'business', 'claim': 'Polymer production',
                              'source_url': 'https://example.org/products',
                              'excerpt': 'Our company makes polymer compounds for processors'}],
                'outbound_authorized': True,
            })
            self.assertEqual(out['processed'], 1)
            self.assertEqual(WORKER.run_batch(owner_user_id='usr_alex',
                                              provider=lambda ctx: {})['processed'], 0)
        task = self.conn.execute('SELECT * FROM tasks WHERE id=?', (self.tid,)).fetchone()
        self.assertEqual(task['processing_state'], 'research_retry_due')
        self.assertIn('unverified_model_leads', task['note'])
        self.assertIn('"outbound_authorized": false', task['note'])
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM contacts').fetchone()[0], 0)
        self.conn.execute("UPDATE tasks SET processing_state='research_review' WHERE id=?", (self.tid,))
        checked = WORKER.reverify_saved_task(
            self.conn, self.tid, verifier=lambda domain, rows: {
                'verified':[dict(rows[0], verification='original_first_party_page_exact_quote')],
                'rejected':[], 'verified_count':1, 'checked':1})
        self.assertEqual(checked['verified_count'], 1)
        self.assertIn('original_first_party_checked', self.conn.execute(
            'SELECT note FROM tasks WHERE id=?',(self.tid,)).fetchone()[0])


    def test_external_worker_prefetch_budget_and_exact_quote(self):
        import json
        import provider_independent_research as R
        quote="Our factory makes polymer compounds for industrial customers."
        pages={"https://example.org/":"<html><a href='/products'>Products</a></html>",
               "https://example.org/products":"<html>"+quote+"</html>"}
        def provider(ctx):
            self.assertEqual(len(ctx["crm_independent_research"]["pages"]),2)
            self.assertEqual(ctx["remaining_source_attempts"],ctx["research_budget"]["max_sources"]-2)
            return {"buyer_fit_assessment":"uncertain","evidence":[
                {"dimension":"business","claim":"Polymer production","source_url":"https://example.org/products","excerpt":quote}],
                "outbound_authorized":False}
        with mock.patch.dict(os.environ,{WORKER.FLAG:'1',WORKER.COHORT_FLAG:'CUS-V2'}),mock.patch.object(WORKER.SCOPE,'active_company',return_value='LANJING'),mock.patch.object(WORKER,'get_conn',side_effect=lambda:db.get_conn(self.path)),mock.patch.object(WORKER.AI,'active_profile',return_value={"id":"external"}),mock.patch.object(WORKER.AI,'quota_wait_state',return_value=None),mock.patch.object(WORKER.AI,'research_prospect_business',side_effect=provider),mock.patch.object(R,'fetch_official',side_effect=lambda domain,url:pages[url]) as fetch:
            out=WORKER.run_batch(owner_user_id='usr_alex')
            self.assertEqual(fetch.call_count,2)
        self.assertEqual(out['items'][0]['status'],'verified_original_source_review')
        note=json.loads(self.conn.execute("SELECT note FROM tasks WHERE id=?",(self.tid,)).fetchone()[0])
        self.assertEqual(note['source_attempts_consumed'],2)
        self.assertEqual(note['round_source_attempts'],2)
        self.assertEqual(len(note['crm_prefetch_attempts']),2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_native_reservation_survives_interruption_and_settlement_is_idempotent(self):
        import json
        from antigravity_worker_budget import ProspectSourceAccount
        self.conn.execute("UPDATE tasks SET processing_state='research_running' WHERE id=?",(self.tid,))
        self.conn.commit()
        item={"task_id":self.tid,"customer_id":"CUS-V2","attempt_index":0}
        ctx={"source_attempts_consumed":0,"remaining_source_attempts":3}
        account=ProspectSourceAccount(self.conn,item,ctx,"usr_alex")
        wrong=ProspectSourceAccount(self.conn,item,ctx,"usr_iris")
        key="a"*64
        with self.assertRaises(WORKER.AI.ProviderQuotaError):wrong.reserve(key,2)
        account.reserve(key,2)
        note=lambda:json.loads(self.conn.execute("SELECT note FROM tasks WHERE id=?",(self.tid,)).fetchone()[0])
        self.assertEqual(note()["source_attempts_consumed"],2)
        with self.assertRaises(WORKER.AI.ProviderResultUncertain):account.reserve(key,2)
        with self.assertRaises(WORKER.AI.ProviderQuotaError):account.reserve("b"*64,2)
        with self.assertRaises(WORKER.AI.ProviderResultUncertain):account.assert_settled(key[:20],1)
        account.settle(key,1);account.settle(key,1)
        account.assert_settled(key[:20],1)
        self.assertEqual(note()["source_attempts_consumed"],1)
        account.reserve("c"*64,2);account.settle("c"*64,0)
        self.assertEqual(note()["source_attempts_consumed"],1)
        account.reserve("d"*64,0);account.settle("d"*64,0)
        account.assert_settled("d"*20,0)
        self.assertEqual(note()["source_attempts_consumed"],1)

    def test_native_worker_reuses_receipt_without_second_network_fetch(self):
        import json
        from pathlib import Path
        from contextlib import ExitStack
        import antigravity_agent_transport as T
        import antigravity_research_transport as RT
        import provider_profiles as P
        import email_ai_provider as A
        from test_antigravity_crm_task import fixture
        task="research_prospect_business_v2"
        quote="Our synthetic factory makes polymer compounds for industrial customers."
        url="https://example.org/products"
        row={"dimension":"business","claim":"Polymer production","source_url":url,"excerpt":quote,
             "source_date":"","confidence_reason":"Synthetic exact quote"}
        data=fixture(A._codex_schema(task))
        data["evidence"]=[row]
        data["buyer_fit_assessment"]="uncertain"
        reply=T.AgentResult(data,"fixture-session",{k:1 for k in T.USAGE},1.0,P.NEON_MODEL)
        original={"status":"opened_original","url":url,"final_url":url,"fetched_at":"fixture",
                  "body_sha256":"a"*64,"excerpt":quote,"truncated":False}
        with tempfile.TemporaryDirectory() as td,ExitStack() as stack:
            settings=Path(td)/"settings.json"
            stack.enter_context(mock.patch.dict(os.environ,{WORKER.FLAG:"1",WORKER.COHORT_FLAG:"CUS-V2"}))
            for obj,name,value in ((WORKER.SCOPE,"active_company",lambda:"LANJING"),
                (WORKER,"get_conn",lambda:db.get_conn(self.path)),(A,"RUNTIME_SETTINGS_PATH",settings),
                (A,"MODE","codex"),(A,"resolve_antigravity_bin",lambda:"/fixture/agy"),
                (P,"native_activation_ready",lambda:True),(A,"_persist_provider_call_audit",lambda *a,**k:True)):
                stack.enter_context(mock.patch.object(obj,name,value))
            stack.enter_context(mock.patch("ai_mail_validation_log.note_provider"))
            P.set_manual(settings,P.NEON_ID,True)
            run=stack.enter_context(mock.patch.object(RT,"run_isolated",return_value=RT.ResearchResult(reply,0,1,(original,),0,1)))
            fetch=stack.enter_context(mock.patch.object(WORKER.EVIDENCE_VERIFY.WEBSITE,"_default_fetch",side_effect=AssertionError("unexpected network fetch")))
            out=WORKER.run_batch(owner_user_id="usr_alex")
            run.assert_called_once();fetch.assert_not_called()
        self.assertEqual(out["items"][0]["status"],"verified_original_source_review",out)
        note=json.loads(self.conn.execute("SELECT note FROM tasks WHERE id=?",(self.tid,)).fetchone()[0])
        self.assertEqual(note["source_attempts_consumed"],1)
        self.assertEqual(note["round_source_attempts"],1)
        self.assertEqual(len(note["native_source_reservations"]),1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_external_quota_after_prefetch_preserves_consumed_source_budget(self):
        import json
        import provider_independent_research as R
        with mock.patch.dict(os.environ,{WORKER.FLAG:'1',WORKER.COHORT_FLAG:'CUS-V2'}),mock.patch.object(WORKER.SCOPE,'active_company',return_value='LANJING'),mock.patch.object(WORKER,'get_conn',side_effect=lambda:db.get_conn(self.path)),mock.patch.object(WORKER.AI,'active_profile',return_value={"id":"external"}),mock.patch.object(WORKER.AI,'quota_wait_state',return_value=None),mock.patch.object(WORKER.AI,'research_prospect_business',side_effect=WORKER.AI.ProviderQuotaError("provider_quota_wait")),mock.patch.object(R,'fetch_official',return_value="<html><a href='/products'>Products</a></html>") as fetch:
            out=WORKER.run_batch(owner_user_id='usr_alex')
        self.assertEqual(out['items'][0]['status'],'provider_paused_no_call')
        row=self.conn.execute("SELECT note,attempt_index,processing_state FROM tasks WHERE id=?",(self.tid,)).fetchone()
        self.assertEqual(int(row['attempt_index'] or 0),0)
        self.assertEqual(row['processing_state'],'research_retry_due')
        self.assertEqual(json.loads(row['note'])['source_attempts_consumed'],fetch.call_count)
        self.assertEqual(len(json.loads(row['note'])['crm_prefetch_pages']),2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)


if __name__ == '__main__':
    unittest.main()
