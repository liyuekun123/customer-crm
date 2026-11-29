"""AG-07 real provider entry routing with synthetic data and mock inference."""
import tempfile
import unittest
from datetime import datetime,timezone,timedelta
from dataclasses import asdict,replace
from pathlib import Path
from unittest.mock import Mock,patch
from contextlib import ExitStack
import email_ai_provider as AIP
import agent_writing_entrypoints as W
from agent_contracts import digest,canonical,Capability,Status
from agent_security import Grant,SecurityPolicy,CATEGORIES
from agent_knowledge_tools import KnowledgeTools
from agent_research_loop import ResearchLoop,ToolGateway,SessionJournal
from agent_runtime import AgentRuntime
from agent_session_receipt import ApplicationReceipt
from agent_provider_adapter import FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,TransportFailure
from test_agent_research_loop import req,response,build_tools
from test_agent_knowledge_tools import fixture,row
from test_agent_provider_adapter import emit_final
from test_agent_session_receipt import policy
from test_provider_autonomous_research import example

PROFILE={"id":"synthetic-profile","model":"synthetic-model","base_url":"https://example.test/v1"}
TASKS=(
 ("first_touch","generate_initial_outreach_v1","generate_initial_outreach","INITIAL_OUTREACH_PROMPT_VERSION"),
 ("ai_rewrite","generate_initial_outreach_v1","generate_initial_outreach","INITIAL_OUTREACH_PROMPT_VERSION"),
 ("ai_rewrite","generate_customer_followup_v1","generate_followup","FOLLOWUP_PROMPT_VERSION"),
 ("followup","generate_customer_followup_v1","generate_followup","FOLLOWUP_PROMPT_VERSION"),
 ("reply","analyze_customer_reply_v1","analyze","REPLY_PROMPT_VERSION"),
 ("whatsapp_reply","generate_whatsapp_reply_assist_v1","generate_whatsapp_reply","WHATSAPP_REPLY_PROMPT_VERSION"),
 ("whatsapp_bounce","generate_bounce_recovery_whatsapp_v1","generate_bounce_recovery_whatsapp","BOUNCE_RECOVERY_WHATSAPP_PROMPT_VERSION"),
 ("whatsapp_opportunity","generate_opportunity_whatsapp_v1","generate_opportunity_whatsapp","OPPORTUNITY_WHATSAPP_PROMPT_VERSION"),
 ("linkedin","generate_linkedin_outreach_v1","generate_linkedin_outreach","LINKEDIN_OUTREACH_PROMPT_VERSION"),
)


class WritingEntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.admit=Mock(return_value=True)
        self.source=Mock(return_value=True)
        self.i=0

    def prepare(self,lane,task,version,model=None,protocol=FUNCTION,context=None,frame_changes=None,
                exact_context=None):
        self.i+=1
        raw={"customer_id":"CUS-SYN","contact":{"id":"CON-SYN","email":"buyer@example.test"},
             "sender_identity":{"name":"Synthetic Sender","email":"sender@example.test","verified_owner_user_id":"OWNER-SYN"},
             "luoke_business_context":{"customer_copy_policy":{"mandatory":True}},
             "full_mailbox":"NOT AUTHORIZED FOR MODEL"}
        frame={"lane":lane,"stage":"first_touch" if lane=="first_touch" else lane,
            "owner_user_id":"OWNER-SYN","sender_account":"MAIL-SYN","sender_name":"Synthetic Sender",
            "sender_email":"sender@example.test","recipient_email":"buyer@example.test","contact_id":"CON-SYN",
            "thread_id":"THREAD-SYN","thread_subject":"Re: Polymer supply",
            "commercial_commitments":{"quote":"Previously quoted; reconfirm validity"},
            "attachment_facts":{"TDS":"not attached; available only if verified"}}
        if lane=="ai_rewrite":
            raw["review_rewrite"]={"source_email_id":"EML-SYN","source_was_never_sent":True,
                "previous_unsent_draft_subject":"Old unsent subject","previous_unsent_draft_body":"Old unsent body",
                "user_guidance":"Keep the request concise and ask about sample size."}
            frame.update(raw["review_rewrite"])
            frame["owner_guidance"]=frame.pop("user_guidance")
            frame["source_content_hash"]=digest("Old unsent body")
        if context:raw.update(context)
        if exact_context is not None:raw=exact_context
        if frame_changes:frame.update(frame_changes)
        schema=AIP._codex_schema(task)
        r=req(protocol,task_id="TASK-WR-"+str(self.i),task_name=task,prompt_version=version,
              policy_version=W.policy_version(),business_schema=schema,
              context={"provider_input_hash":digest(raw),"writing":frame})
        _,a,snap=fixture(r,thread_rows=[row(r,body="Please confirm the sample quantity and quote validity.")])
        snap=W.writing_context(r,snap)
        projection={"company":snap.data["company"],"recipient":snap.data["recipient"],"writing":frame}
        grant=Grant(a,digest(asdict(r.provider_route)),r.input_snapshot_hash,digest(projection),
                    CATEGORIES,r.allowed_tools,"synthetic-r1",True,
                    (datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat())
        sec=SecurityPolicy(r,grant,reauthorize=lambda _:grant,public_query=lambda *_:False,
                           public_url=lambda *_:False,knowledge_snapshot=snap,isolated_test_enabled=True)
        k=KnowledgeTools(r,snap,reauthorize=sec.knowledge_access,authorize=sec,isolated_test_enabled=True)
        tools=ToolGateway(r,knowledge=k)
        if model is None:model=Mock(return_value=emit_final(protocol,self.final(task)))
        loop=ResearchLoop(journal_root=self.root,mock_transport=model,gateway=tools,
            authorize=sec,project_context=lambda _:projection,isolated_test_enabled=True,
            budget_policy=policy(r),business_admit=self.admit,source_reserve=self.source)
        return r,raw,W.WritingPlan(r,AgentRuntime(research_loop=loop,isolated_test_enabled=True),isolated_test_enabled=True),model

    def final(self,task):
        def ex(rule):
            if "enum" in rule:return rule["enum"][0]
            return {"object":lambda:{k:ex(v) for k,v in rule["properties"].items()},
                    "array":lambda:[],"string":lambda:"synthetic","integer":lambda:0,
                    "boolean":lambda:False,"number":lambda:0.9}[rule["type"]]()
        result=ex(AIP._codex_schema(task))
        for key in ("suggested_subject","suggested_reply_subject"):
            if key in result:result[key]="Re: Polymer supply"
        for key in ("suggested_body","suggested_reply_body","suggested_message"):
            if key in result:result[key]="Hello Synthetic Contact, can we confirm the relevant grade and sample size?"
        result["research"]["status"]="not_needed"
        return result

    def call_entry(self,fn,raw,plan,mode="codex",profile=PROFILE):
        with ExitStack() as stack:
            stack.enter_context(patch.object(AIP,"MODE",mode))
            stack.enter_context(patch.object(AIP,"active_profile",return_value=profile))
            stack.enter_context(patch.object(AIP.PROFILES,"read",return_value={}))
            stack.enter_context(patch.object(AIP,"require_provider_enabled"))
            stack.enter_context(patch("quickemailverification_service.require_provider_context"))
            legacy=stack.enter_context(patch.object(AIP,"_compatible_chat",side_effect=AssertionError("unexpected legacy API")))
            native=stack.enter_context(patch.object(AIP,"_native_codex_request",side_effect=AssertionError("unexpected native API")))
            stack.enter_context(W.isolated_plan(plan))
            result=getattr(AIP,fn)(raw)
            legacy.assert_not_called()
            native.assert_not_called()
            return result

    def test_all_existing_writing_task_entrypoints_share_runtime_and_schema(self):
        for i,(lane,task,fn,version_key) in enumerate(TASKS):
            with self.subTest(lane=lane,task=task):
                version=getattr(AIP,version_key)
                proto=(FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT)[i%3]
                r,raw,plan,model=self.prepare(lane,task,version,protocol=proto)
                result=self.call_entry(fn,raw,plan,mode="http" if i%2 else "codex")
                audit=result.pop("_provider_audit")
                self.assertEqual(result,self.final(task))
                self.assertTrue(audit["human_approval_required"])
                self.assertEqual(audit["agent_logical_request_id"],r.logical_request_id)
                self.assertIsNone(audit["result_receipt_id"])
                payload=canonical(model.call_args.args[0])
                self.assertIn("Synthetic Sender",payload)
                self.assertIn("Previously quoted",payload)
                self.assertIn("not attached",payload)
                self.assertNotIn("NOT AUTHORIZED FOR MODEL",payload)
                if task in AIP.WRITING_POLICY.EMAIL_TASKS:
                    self.assertIn("SOLE AUTHORITY FOR CUSTOMER EMAIL VOICE",payload)
                if lane=="ai_rewrite":
                    self.assertIn("Keep the request concise",payload)
                    self.assertIn("Old unsent body",payload)
                with SessionJournal(self.root,r) as j:
                    self.assertEqual(ApplicationReceipt(j.folder,r).received(result)["status"],"received_not_applied")
                again=self.call_entry(fn,raw,plan)
                self.assertEqual(again["_provider_audit"]["agent_logical_request_id"],r.logical_request_id)
                model.assert_called_once()

    def test_followup_research_first_and_reply_waiting_preserve_empty_body(self):
        for lane,task,fn,vkey in (TASKS[3],TASKS[4]):
            final=self.final(task)
            if lane=="followup":
                final.update(followup_decision="research_first",decision_reason="Need more evidence",suggested_body="")
            else:
                final.update(reply_decision="review_later",reply_decision_reason="Wait for buyer",suggested_reply_body="",review_after_days=7)
            model=Mock(return_value=emit_final(FUNCTION,final))
            _,raw,plan,_=self.prepare(lane,task,getattr(AIP,vkey),model=model)
            result=self.call_entry(fn,raw,plan)
            result.pop("_provider_audit")
            self.assertEqual(result,final)
            model.assert_called_once()

    def test_read_bound_history_and_catalogue_on_demand(self):
        task=TASKS[4][1]
        seen=[]
        def model(body):
            seen.append(body)
            if len(seen)==1:return response(FUNCTION,"a","read_communication_history",thread_id="THREAD-SYN")
            if len(seen)==2:
                self.assertIn("confirm the sample quantity",canonical(body))
                return response(FUNCTION,"b","search_product_catalog",query="UV-531")
            self.assertIn("BP-12",canonical(body))
            return emit_final(FUNCTION,self.final(task))
        _,raw,plan,_=self.prepare("reply",task,AIP.REPLY_PROMPT_VERSION,model=model)
        result=self.call_entry("analyze",raw,plan)
        self.assertEqual(len(seen),3)
        self.assertEqual(result["_provider_audit"]["research_activity"]["tool_executions"],2)

    def test_changed_context_route_sender_and_disabled_plan_fail_before_model(self):
        lane,task,fn,vkey=TASKS[0]
        _,raw,plan,model=self.prepare(lane,task,getattr(AIP,vkey))
        for changed,profile in ((dict(raw,customer_id="OTHER"),PROFILE),
                               (raw,dict(PROFILE,model="other")),
                               (raw,None)):
            with self.assertRaises(AIP.EmailAIError):
                self.call_entry(fn,changed,plan,profile=profile)
        model.assert_not_called()
        with self.assertRaises(W.WritingAdapterError):
            W.WritingPlan(plan.request,plan.runtime)
        with self.assertRaises(W.WritingAdapterError):
            self.prepare(lane,task,getattr(AIP,vkey),frame_changes={"sender_account":"OTHER"})
        _,raw,plan,model=self.prepare(lane,task,getattr(AIP,vkey),
                                      frame_changes={"sender_email":"other@example.test"})
        with self.assertRaisesRegex(AIP.EmailAIError,"writing_original_identity_changed"):
            self.call_entry(fn,raw,plan)
        model.assert_not_called()

    def test_rewrite_guidance_and_original_hash_binding(self):
        lane,task,fn,vkey=TASKS[1]
        _,raw,plan,model=self.prepare(lane,task,getattr(AIP,vkey),frame_changes={"owner_guidance":"different"})
        with self.assertRaisesRegex(AIP.EmailAIError,"rewrite_guidance_changed"):
            self.call_entry(fn,raw,plan)
        model.assert_not_called()
        with self.assertRaisesRegex(W.WritingAdapterError,"rewrite_source_not_bound"):
            self.prepare(lane,task,getattr(AIP,vkey),frame_changes={"source_was_never_sent":False})

    def test_qev_preflight_and_provider_policy_are_not_bypassed(self):
        lane,task,fn,vkey=TASKS[0]
        _,raw,plan,model=self.prepare(lane,task,getattr(AIP,vkey))
        with patch.object(AIP,"MODE","codex"),patch("quickemailverification_service.require_provider_context",side_effect=ValueError("synthetic QEV denied")),W.isolated_plan(plan):
            with self.assertRaisesRegex(ValueError,"QEV denied"):
                AIP.generate_initial_outreach(raw)
        model.assert_not_called()
        _,raw,plan,model=self.prepare(lane,task,getattr(AIP,vkey),
                                      context={"luoke_business_context":{}})
        with self.assertRaisesRegex(AIP.EmailAIError,"customer_copy_policy"):
            self.call_entry(fn,raw,plan)
        model.assert_not_called()

    def test_unknown_outcome_never_falls_back_or_replays(self):
        lane,task,fn,vkey=TASKS[0]
        model=Mock(side_effect=TransportFailure("timeout"))
        _,raw,plan,_=self.prepare(lane,task,getattr(AIP,vkey),model=model)
        for _ in range(2):
            with self.assertRaisesRegex(AIP.EmailAIError,"agent_writing_result_uncertain"):
                self.call_entry(fn,raw,plan)
        model.assert_called_once()

    def test_default_provider_route_untouched(self):
        self.assertFalse(W.active())
        with patch.object(AIP,"_native_codex_request",return_value={"summary":"native"}) as native:
            self.assertEqual(AIP._invoke_profile(None,"generate_initial_outreach_v1","v",{}),{"summary":"native"})
            native.assert_called_once()

    def test_priority_parent_receipt_requires_bound_child_and_never_falls_back(self):
        lane,task,fn,vkey=TASKS[0]
        r,raw,plan,model=self.prepare(lane,task,getattr(AIP,vkey))
        routes=[("codex",None,{},True),(PROFILE["id"],PROFILE,{},True)]
        with patch.object(AIP,"MODE","codex"), \
             patch.object(AIP.PROFILES,"read",return_value={"priority_order":["codex",PROFILE["id"]]}), \
             patch.object(AIP,"_priority_routes",return_value=({},routes)), \
             patch.object(AIP,"require_provider_enabled"), \
             patch("quickemailverification_service.require_provider_context"), \
             patch.object(AIP,"_native_codex_request") as native, \
             patch.object(AIP,"_compatible_chat") as old_http,W.isolated_plan(plan):
            first=AIP.generate_initial_outreach(raw)
            again=AIP.generate_initial_outreach(raw)
            self.assertEqual(first["suggested_body"],again["suggested_body"])
            self.assertEqual(again["_provider_audit"]["result_delivery_source"],"cached")
            model.assert_called_once()
            # The original parent result alone is never a new-call permit.
            terminal=sorted((self.root/r.logical_request_id).glob("*.json"))[-1]
            terminal.unlink()
            with self.assertRaisesRegex(AIP.EmailAIError,"writing_cached_child_missing"):
                AIP.generate_initial_outreach(raw)
            native.assert_not_called()
            old_http.assert_not_called()
            model.assert_called_once()
        self.assertTrue((self.root/"isolated_priority_receipts").is_dir())

    def test_existing_three_adapters_use_gateway_and_preserve_original_reviews(self):
        import os
        import sqlite3
        import ai_commercial_context_service as C
        import ai_writing_first_touch_adapter as FIRST
        import ai_writing_rewrite_adapter as REWRITE
        import ai_writing_correspondence_adapter as CORRESP
        from test_agent_knowledge_tools import context as commercial
        from ai_sales_draft_service import WriterError
        conn=sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory=sqlite3.Row
        conn.executescript("""
          CREATE TABLE customers(id TEXT,owner_user_id TEXT);
          INSERT INTO customers VALUES('CUS-SYN','OWNER-SYN');
          CREATE TABLE contacts(id TEXT,customer_id TEXT,email TEXT,name TEXT,role TEXT,role_class TEXT);
          INSERT INTO contacts VALUES('CON-SYN','CUS-SYN','buyer@example.test','Synthetic Contact','Purchasing','采购');
        """)
        customer={"id":"CUS-SYN","owner_user_id":"OWNER-SYN","name":"Synthetic Buyer"}
        contact=dict(conn.execute("SELECT * FROM contacts").fetchone())
        base={"customer_id":"CUS-SYN",
              "contact":{"id":"CON-SYN","email":"buyer@example.test"},
              "sender_identity":{"name":"Synthetic Sender","email":"sender@example.test","verified_owner_user_id":"OWNER-SYN"},
              "luoke_business_context":{"customer_copy_policy":{"mandatory":True}}}
        for lane,task,fn,vkey in (TASKS[0],TASKS[1],TASKS[3],TASKS[4]):
            with self.subTest(lane=lane):
                stage={"first_touch":"first_touch","ai_rewrite":"first_touch",
                       "followup":"followup","reply":"reply"}[lane]
                c=commercial(req(),stage=stage)
                raw=dict(base)
                if lane=="ai_rewrite":
                    raw["review_rewrite"]={"source_email_id":"EML-SYN","source_was_never_sent":True,
                        "previous_unsent_draft_subject":"Old unsent subject",
                        "previous_unsent_draft_body":"Old unsent body",
                        "user_guidance":"Keep the request concise and ask about sample size."}
                result=self.final(task)
                if task==TASKS[0][1]:result["suggested_subject"]="Polymer additives supply"
                else:
                    for key in ("suggested_subject","suggested_reply_subject"):
                        if key in result:result[key]="Model proposed different subject"
                if lane=="reply":result["reply_decision"]="reply_now"
                model=Mock(return_value=emit_final(FUNCTION,result))
                plans=[]
                def provider(payload):
                    _,bound,plan,_=self.prepare(lane,task,getattr(AIP,vkey),model=model,
                        exact_context=payload,frame_changes={"stage":stage})
                    plans.append(plan)
                    return self.call_entry(fn,bound,plan)
                trace={}
                before=conn.total_changes
                with patch.dict(os.environ,{"AI_WRITING_PIPELINE_MODES":canonical({lane:"v3"})}), \
                     patch.object(C,"build",return_value=c), \
                     patch("email_engagement_service.ai_context",return_value={"open_signal_count":0,"link_interest":[]}), \
                     patch("quickemailverification_service.required",return_value=False):
                    if lane=="first_touch":
                        out=FIRST.generate(conn,customer,contact,raw,legacy_provider=provider,trace=trace)
                    elif lane=="ai_rewrite":
                        original={"id":"EML-SYN","to_addr":contact["email"],"subject":"Old unsent subject"}
                        out=REWRITE.generate(conn,original,customer,contact,"OWNER-SYN",raw,
                                             parent=None,legacy_provider=provider,trace=trace)
                    else:
                        out=CORRESP.generate(conn,"CUS-SYN","CON-SYN",raw,lane=lane,
                            legacy_provider=provider,analysis=lane=="reply",trace=trace,
                            thread_subject="Re: Polymer supply")
                self.assertEqual(conn.total_changes,before)
                self.assertEqual(len(plans),1)
                model.assert_called_once()
                self.assertEqual(out["_provider_audit"]["agent_logical_request_id"],plans[0].request.logical_request_id)
                if lane=="reply":
                    self.assertEqual(out["suggested_reply_subject"],"Re: Polymer supply")
                    self.assertEqual(out["reply_body"],out["suggested_reply_body"])
                    self.assertNotIn("three_layer_awaiting_human",trace)
                elif lane=="followup":
                    self.assertEqual(out["suggested_subject"],"Re: Polymer supply")
                self.assertIn("three_layer_soft_notes",trace)
        # Real reply schema must not bypass the existing material-fact review.
        bad=self.final(TASKS[4][1])
        bad.update(suggested_reply_body="We own our factory.",reply_decision="reply_now")
        model=Mock(return_value=emit_final(FUNCTION,bad))
        def bad_provider(payload):
            _,bound,plan,_=self.prepare("reply",TASKS[4][1],AIP.REPLY_PROMPT_VERSION,
                                        model=model,exact_context=payload)
            return self.call_entry("analyze",bound,plan)
        with patch.dict(os.environ,{"AI_WRITING_PIPELINE_MODES":'{"reply":"v3"}'}), \
             patch.object(C,"build",return_value=commercial(req(),stage="reply")), \
             patch("email_engagement_service.ai_context",return_value={"open_signal_count":0,"link_interest":[]}), \
             patch("quickemailverification_service.required",return_value=False):
            with self.assertRaisesRegex(WriterError,"three-layer factual review"):
                CORRESP.generate(conn,"CUS-SYN","CON-SYN",base,lane="reply",analysis=True,
                    legacy_provider=bad_provider,thread_subject="Re: Polymer supply")
        model.assert_called_once()
