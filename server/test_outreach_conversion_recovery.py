"""Synthetic tests for executable-lane priority and source-targeted recovery."""
import os,unittest,json,tempfile,sqlite3
from unittest.mock import patch,Mock
import db
import outreach_conversion_recovery as R
import prospect_web_search as S
import prospect_website_research as W
import prospect_first_touch_v3 as FT
import task_gate_service as G
import worker_orchestrator_service as O
import test_prospect_procurement_first_v3 as FIX

class ConversionTests(unittest.TestCase):
    setUp=FIX.ProcurementFirstTests.setUp
    tearDown=FIX.ProcurementFirstTests.tearDown
    _seed_promotable_candidate=FIX.ProcurementFirstTests._seed_promotable_candidate
    contact=FIX.ProcurementFirstTests.contact

    def test_gate_precedence_requires_actual_executor_eligibility(self):
        items=[{"gate_type":"provider_failure","can_execute_now":True,"task_id":"old"},
            {"gate_type":"no_contact","can_execute_now":False,"task_id":"manual"},
            {"gate_type":"no_valid_email","can_execute_now":True,"task_id":"ready"}]
        self.assertEqual([x["task_id"] for x in R.gate_candidates({"count":3,"items":items})],["ready"])
    def test_unexecutable_provider_does_not_block(self):
        self.assertEqual(R.provider_candidates(self.conn,[{"state":"provider_retry","task_id":"missing"}],provider_ready=True),[])
        self.assertEqual(R.provider_candidates(self.conn,[{"state":"provider_retry"}],provider_ready=False),[])
    def test_operator_pause_restores_approval_only_not_draft_or_send(self):
        import prospect_promotion_service as PROM
        self._seed_promotable_candidate()
        with patch.dict(os.environ,{"CRM_PROSPECT_POST_PROMOTION_V3":"0","CRM_PROSPECT_PROCUREMENT_FIRST_V3":"0"}):
            p=PROM.promote_candidate(self.conn,"PRO-P",actor="daily_acquisition")
            cid=p["customer_id"];tid=p["task_id"];stamp=db.now_str()
            self.conn.execute("""UPDATE tasks SET task_type='first_touch',status='open',processing_state='needs_human',
                is_send=0,requires_approval=0,note=? WHERE id=?""",
                ("agent_source=prospect:PRO-P:initial\nagent_channel=email\nv3_first_touch_result=provider_paused",tid))
            self.conn.execute("""INSERT INTO tasks(id,customer_id,action,kind,task_type,status,processing_state,note,created_at,updated_at)
                VALUES('TSK-LEGACY-PAUSE',?,'fixture','waiting','human_review','open','idle',?,?,?)""",
                (cid,"agent_source=prospect:PRO-P:initial-blocked\n原因："+R.PAUSED_REASON,stamp,stamp))
            G.upsert_gate(self.conn,task_id="TSK-LEGACY-PAUSE",gate_type="provider_failure",gate_source="agent_initial",
                evidence={"candidate_id":"PRO-P","reason":R.PAUSED_REASON,"task_id":tid})
            # Exercise the exact migration, with only the existing eligibility
            # decision mocked. No provider execution.
            with patch.object(FT,"state",return_value={"eligible":True}):
                result=R.restore_paused_initial(self.conn,provider_ready=True)
                self.assertEqual(len(result),1,result)
                self.assertEqual(R.restore_paused_initial(self.conn,provider_ready=True),[])
            self.assertEqual(tuple(self.conn.execute("SELECT is_send,requires_approval,processing_state FROM tasks WHERE id=?",(tid,)).fetchone()),(1,1,"needs_human"))
            self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id='TSK-LEGACY-PAUSE'").fetchone()[0],"closed")
            self.assertEqual(G.current_gate(self.conn,result[0]["wait_task"])["gate_type"],"provider_failure")
            self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM provider_call_audit").fetchone()[0],0)
    def test_zero_yield_alert_only_account_with_free_capacity(self):
        data={"day":"2099-01-01","accounts":[
            {"owner_user_id":"usr_alex","prospect_research":50,"prospect_remaining":0,"first_touch":0,"remaining_email":25},
            {"owner_user_id":"usr_iris","prospect_research":50,"prospect_remaining":0,"first_touch":0,"remaining_email":0}]}
        self.assertEqual(R.zero_yield_alerts(self.conn,data)["active"],1)
        self.assertEqual(R.zero_yield_alerts(self.conn,data)["active"],1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM crm_notifications WHERE dedupe_key LIKE 'account-zero-first-touch:%'").fetchone()[0],1)
        data["accounts"][0]["first_touch"]=1
        self.assertEqual(R.zero_yield_alerts(self.conn,data)["active"],0)
        self.assertEqual(self.conn.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key LIKE 'account-zero-first-touch:%'").fetchone()[0],1)

class SourcesTests(unittest.TestCase):
    def test_search_falls_through_offtopic_first_endpoint(self):
        off={"title":"Unrelated result","url":"https://other.example/"}
        good={"title":"Synthetic Buyer Company","url":"https://buyer.example/"}
        client=Mock();client.__enter__=Mock(return_value=client);client.__exit__=Mock(return_value=False)
        client.get.return_value.text="fixture"
        with patch.object(S.httpx,"Client",return_value=client),patch.object(S,"_parse_duck_html",return_value=[off]),patch.object(S,"_parse_html",return_value=[good]),patch.object(S,"_parse_rss") as rss:
            self.assertEqual(S.search("buyer",3,relevance=lambda x:"Buyer" in x["title"]),[good])
            self.assertEqual(client.get.call_count,2);rss.assert_not_called()
    def test_focused_website_research_prefers_new_product_and_procurement_pages(self):
        home="https://buyer.example/"
        pages={home:'<h1>Synthetic Buyer</h1><a href="/contact">Contact</a><a href="/team">Management team</a><a href="/products">Products</a><a href="/applications">Applications</a>',
            home+"contact":"<h1>Contact</h1>",home+"team":"<h1>Management team</h1>",
            home+"products":"<h1>Products</h1>",home+"applications":"<h1>Applications</h1>"}
        seen=[]
        def fetch(u):seen.append(u);return pages[u]
        with patch.object(W,"_balanced_research_links",return_value=[(home+"contact","contact"),(home+"products","products"),(home+"team","team"),(home+"applications","applications")]):
            W.research_website(home,[],max_pages=3,fetcher=fetch,research_focus="business_evidence",prior_page_urls=[home,home+"products",home+"contact"])
        self.assertEqual(seen,[home,home+"applications",home+"team"])
