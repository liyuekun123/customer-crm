"""AG-08 synthetic worker and provider boundary tests; no live model or web."""
import os
import tempfile
import unittest
from dataclasses import asdict,replace
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import Mock,patch
from contextlib import ExitStack
import email_ai_provider as AIP
import agent_research_entrypoints as E
import agent_writing_entrypoints as ENTRY
from agent_contracts import digest,canonical,Capability,Status
from agent_security import Grant,SecurityPolicy
from agent_knowledge_tools import KnowledgeTools,build_snapshot
from agent_web_tools import WebTools
from agent_evidence import TargetAttestation
from agent_research_loop import ResearchLoop,ToolGateway
from agent_runtime import AgentRuntime
from agent_provider_adapter import FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT,TransportFailure
from test_agent_research_loop import req,response
from test_agent_knowledge_tools import scope,context
from test_agent_provider_adapter import emit_final
from test_agent_web_tools import page
from test_agent_session_receipt import policy

PROFILE={"id":"synthetic-profile","model":"synthetic-model","base_url":"https://example.test/v1"}
PROSPECT="research_prospect_business_v2"
CONTACT="discover_procurement_contacts_v1"
VERSION={PROSPECT:"evidence-led-prospect-v2",CONTACT:"procurement-public-sources-v1"}
URL="https://example.org/products"
QUOTE="Synthetic Polymer Buyer manufactures polymer compounds for industrial customers."
TEAM="Synthetic Polymer Buyer. Dana Person Procurement Manager. Sam Former Former Purchasing Director. Pat Buyer Procurement Engineer. sales@example.org"
TEAM_URL="https://example.org/team"


def example(schema):
    if "enum" in schema:return schema["enum"][0]
    return {"object":lambda:{k:example(v) for k,v in schema["properties"].items()},
        "array":lambda:[],"string":lambda:"synthetic","integer":lambda:0,
        "boolean":lambda:False,"number":lambda:0.9}[schema["type"]]()


class ResearchEntryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.seq=0

    def plan(self,task,raw,model,*,protocol=FUNCTION,owner="OWNER-SYN",task_id=None,attested=True,source_budget=3,body=None,url=URL):
        self.seq+=1
        public=raw.get("public_company") or {"name":raw["company_name"],"domain":raw.get("official_domain"),"country":raw.get("country")}
        frame={"company_name":public["name"],"official_domain":public.get("domain"),"country":public.get("country"),
               "remaining_source_attempts":raw.get("remaining_source_attempts",source_budget)}
        r=req(protocol,task_name=task,task_id=task_id or "SYN-"+str(self.seq),
              customer_id=raw["customer_id"],owner_user_id=owner,sender_account=None,
              context={"provider_input_hash":digest(raw),"research_frame":frame},
              business_schema=AIP._codex_schema(task),prompt_version=VERSION[task],policy_version=E.VERSION)
        a=scope(r,thread_id=None)
        c=context(r,company={"id":r.customer_id,"owner_user_id":owner,"name":public["name"],
             "domain":public.get("domain"),"country":public.get("country")},evidence=[],correspondence={})
        snap=E.research_context(r,build_snapshot(r,a,commercial=c))
        projection={"company":snap.data["company"],"research_frame":frame}
        categories=frozenset(("company","evidence","products","specs","skills","public_web","research_frame"))
        grant=Grant(a,digest(asdict(r.provider_route)),r.input_snapshot_hash,digest(projection),
                   categories,r.allowed_tools,"synthetic-rev",True,(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat())
        live=[grant]
        sec=SecurityPolicy(r,grant,reauthorize=lambda _:live[0],public_query=lambda *_:True,
              public_url=lambda _,value:value==url,knowledge_snapshot=snap,isolated_test_enabled=True)
        fetch=Mock()
        fetch.fetch.return_value=page(url=url,body=body or ("<p>"+QUOTE+"</p>").encode())
        search=Mock()
        search.search.return_value={"status":"hits","hits":[{"url":url,"title":"Synthetic","snippet":"Hint only"}],"attempts":[]}
        web=WebTools(r,transport=fetch,search_backend=search,authorize=sec,isolated_test_enabled=True)
        know=KnowledgeTools(r,snap,reauthorize=sec.knowledge_access,authorize=sec,isolated_test_enabled=True)
        attest=TargetAttestation(r.logical_request_id,owner,r.customer_id,public["domain"],True,"synthetic-independent-proof",public.get("country") or "") if attested else None
        loop=ResearchLoop(journal_root=self.root,mock_transport=model,gateway=ToolGateway(r,web=web,knowledge=know),
            authorize=sec,project_context=lambda _:projection,isolated_test_enabled=True,
            budget_policy=policy(r,source_attempts=source_budget),business_admit=lambda *_:True,
            source_reserve=lambda *_:True,evidence_attestation=attest)
        return E.ResearchPlan(r,AgentRuntime(research_loop=loop,isolated_test_enabled=True),isolated_test_enabled=True),fetch,live

    def call(self,task,raw,plan):
        with patch.object(AIP,"MODE","codex"),patch.object(AIP,"active_profile",return_value=PROFILE), \
             patch.object(AIP.PROFILES,"read",return_value={}),patch.object(AIP,"require_provider_enabled"), \
             patch("quickemailverification_service.require_provider_context"), \
             patch.object(AIP,"_compatible_chat",side_effect=AssertionError("legacy HTTP called")), \
             patch.object(AIP,"_native_codex_request",side_effect=AssertionError("native called")),ENTRY.isolated_plan(plan):
            return (AIP.research_prospect_business if task==PROSPECT else AIP.discover_procurement_contacts)(raw)

    def prospect_raw(self):
        return {"customer_id":"CUS-SYN","company_name":"Synthetic Polymer Buyer",
                "official_domain":"example.org","country":"","remaining_source_attempts":3,
                "private_notes":"MUST NOT EXPORT"}

    def prospect_final(self):
        data=example(AIP._codex_schema(PROSPECT))
        data.update(buyer_fit_assessment="likely_fit",outbound_authorized=True,sku_purchase_verified=True,
          evidence=[{"dimension":"business","claim":"Manufactures compounds","source_url":URL,
                     "excerpt":QUOTE,"source_date":"","confidence_reason":"literal original"},
                    {"dimension":"category","claim":"Invented purchase","source_url":"https://example.org/fake",
                     "excerpt":"Unopened invented evidence","source_date":"","confidence_reason":"unsupported"}])
        return data

    def test_prospect_autonomous_original_and_unopened_claim_not_promoted(self):
        for proto in (FUNCTION,STRUCTURED_SCHEMA,STRUCTURED_OBJECT):
            raw=self.prospect_raw()
            model=Mock(side_effect=[response(proto,"a","open_webpage",url=URL),
                                   emit_final(proto,self.prospect_final())])
            plan,fetch,_=self.plan(PROSPECT,raw,model,protocol=proto)
            report=self.call(PROSPECT,raw,plan)
            self.assertFalse(report["outbound_authorized"])
            self.assertFalse(report["sku_purchase_verified"])
            verify=plan.verify_prospect(report,"example.org","Synthetic Polymer Buyer")
            self.assertEqual(verify["verified_count"],1)
            self.assertEqual(verify["source_attempts"],0)
            self.assertEqual(verify["rejected"][0]["reason"],"not_in_authorized_gateway_originals")
            self.assertNotIn("MUST NOT EXPORT",canonical(model.call_args_list[0].args[0]))
            again=self.call(PROSPECT,raw,plan)
            self.assertEqual(again["evidence"],report["evidence"])
            self.assertEqual(model.call_count,2)
            fetch.fetch.assert_called_once()
            changed=dict(report,evidence=[])
            with self.assertRaises(ENTRY.WritingAdapterError):plan.opened_originals(changed)

    def test_unattested_domain_never_becomes_first_party_evidence(self):
        raw=self.prospect_raw()
        model=Mock(side_effect=[response(FUNCTION,"a","open_webpage",url=URL),emit_final(FUNCTION,self.prospect_final())])
        plan,_,_=self.plan(PROSPECT,raw,model,attested=False)
        report=self.call(PROSPECT,raw,plan)
        out=plan.verify_prospect(report,"example.org","Synthetic Polymer Buyer")
        self.assertEqual(out["verified_count"],0)
        self.assertEqual(out["secondary"]["verified_count"],0)

    def test_same_name_country_conflict_is_not_qualified(self):
        url="https://synthetic.jp/"
        raw=dict(self.prospect_raw(),official_domain="synthetic.jp",country="South Korea")
        final=self.prospect_final()
        final["evidence"][0]["source_url"]=url
        model=Mock(side_effect=[response(FUNCTION,"a","open_webpage",url=url),emit_final(FUNCTION,final)])
        plan,_,_=self.plan(PROSPECT,raw,model,url=url,body=("<p>"+QUOTE+" Tokyo Japan.</p>").encode())
        report=self.call(PROSPECT,raw,plan)
        self.assertNotIn(url,plan.opened_originals(report))
        self.assertEqual(plan.verify_prospect(report,"synthetic.jp","Synthetic Polymer Buyer")["verified_count"],0)

    def test_missing_source_and_revoked_grant_do_not_refetch(self):
        raw=self.prospect_raw()
        model=Mock(return_value=emit_final(FUNCTION,self.prospect_final()))
        plan,fetch,live=self.plan(PROSPECT,raw,model)
        report=self.call(PROSPECT,raw,plan)
        self.assertEqual(plan.verify_prospect(report,"example.org","Synthetic Polymer Buyer")["verified_count"],0)
        live[0]=replace(live[0],policy_revision="revoked")
        with self.assertRaises(ENTRY.WritingAdapterError):plan.opened_originals(report)
        fetch.fetch.assert_not_called()

    def test_unknown_result_no_retry_and_source_budget_bound(self):
        raw=self.prospect_raw()
        model=Mock(side_effect=TransportFailure("timeout"))
        plan,_,_=self.plan(PROSPECT,raw,model)
        for _ in range(2):
            with self.assertRaises(AIP.EmailAIError) as cm:self.call(PROSPECT,raw,plan)
            self.assertIsInstance(cm.exception.__cause__,AIP.RECEIPTS.OutcomeUncertain)
        model.assert_called_once()
        with self.assertRaisesRegex(ENTRY.WritingAdapterError,"research_source_budget_exceeded"):
            self.plan(PROSPECT,dict(raw,remaining_source_attempts=0),model)

    def test_procurement_literal_name_no_mailbox_and_shared_sales_not_personal(self):
        import lanjing_procurement_contact_research_service as P
        raw={"customer_id":"CUS-SYN","public_company":{"name":"Synthetic Polymer Buyer","domain":"example.org","country":""}}
        final=example(AIP._codex_schema(CONTACT))
        final["research"]["status"]="completed"
        final["contacts"]=[{"name":"Dana Person","job_title":"Procurement Manager","email":"sales@example.org",
               "source_url":TEAM_URL,"evidence_excerpt":"Dana Person Procurement Manager",
               "source_year":"","source_kind":"official","company_relation":"same_company"},
              {"name":"Pat Buyer","job_title":"Procurement Engineer","email":"",
               "source_url":TEAM_URL,"evidence_excerpt":"Pat Buyer Procurement Engineer",
               "source_year":"","source_kind":"official","company_relation":"same_company"}]
        model=Mock(side_effect=[response(FUNCTION,"a","open_webpage",url=TEAM_URL),emit_final(FUNCTION,final)])
        plan,fetch,_=self.plan(CONTACT,raw,model,url=TEAM_URL,body=("<p>"+TEAM+"</p>").encode())
        report=self.call(CONTACT,raw,plan)
        original=plan.opened_originals(report)[TEAM_URL][1]
        for row in report["contacts"]:
            lead=P._independently_supported_ai_person(original,{"name":"Synthetic Polymer Buyer","domain":"example.org"},TEAM_URL,row)
            self.assertIsNotNone(lead)
            self.assertFalse(lead.get("email"))
            self.assertIn("unverified",lead["publication_status"])
        fetch.fetch.assert_called_once()

    def test_real_prospect_worker_gateway_skips_prefetch_and_persists_original(self):
        import prospect_research_v2_worker as W
        from test_prospect_research_v2_worker import OwnerResearchWorkerTests
        import db
        fixture=OwnerResearchWorkerTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        flags={W.FLAG:"1",W.COHORT_FLAG:"CUS-V2"}
        with patch.dict(os.environ,flags),patch.object(W.SCOPE,"active_company",return_value="LANJING"), \
             patch.object(W,"get_conn",side_effect=lambda:db.get_conn(fixture.path)), \
             patch.object(W.AI,"active_profile",return_value=PROFILE),patch.object(W.AI,"quota_wait_state",return_value=None), \
             patch.object(AIP,"MODE","codex"),patch.object(AIP.PROFILES,"read",return_value={}), \
             patch.object(AIP,"require_provider_enabled"),patch("quickemailverification_service.require_provider_context"), \
             patch("provider_independent_research.collect",side_effect=AssertionError("fixed prefetch must not run")) as old, \
             patch.object(AIP,"_compatible_chat",side_effect=AssertionError("old API")):
            item=W.preview(fixture.conn,owner_user_id="usr_alex")["items"][0]
            raw=W._context(fixture.conn,item)
            model=Mock(side_effect=[response(FUNCTION,"a","open_webpage",url=URL),emit_final(FUNCTION,self.prospect_final())])
            plan,fetch,_=self.plan(PROSPECT,raw,model,owner="usr_alex",task_id=fixture.tid)
            from test_agent_web_tools import network,Response
            transport,log=network(Response(body=("<p>"+QUOTE+"</p>").encode()))
            plan.runtime._research_loop.gateway.web.transport=transport
            with ENTRY.isolated_plan(plan):
                out=W.run_batch(owner_user_id="usr_alex")
            self.assertEqual(out["items"][0]["status"],"verified_original_source_review",out)
            self.assertFalse(out["sent"])
            self.assertEqual(fixture.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
            old.assert_not_called()
            fetch.fetch.assert_not_called()
            self.assertEqual(sum(x[0]=="request" for x in log),1)
            import json
            note=json.loads(fixture.conn.execute("SELECT note FROM tasks WHERE id=?",(fixture.tid,)).fetchone()[0])
            self.assertEqual(note["source_attempts_consumed"],1)
            self.assertEqual(note["round_source_attempts"],1)
            self.assertEqual(len(note["gateway_source_reservations"]),1)

    def test_procurement_investigate_uses_gateway_original_without_refetch(self):
        import lanjing_procurement_contact_research_service as P
        customer={"id":"CUS-SYN","name":"Synthetic Polymer Buyer","domain":"example.org","country":""}
        known={"customer_id":"CUS-SYN","official_identity":{"status":"official_alias_for_research"}}
        def old_fetch(url):return "Synthetic Polymer Buyer manufactures polymer compounds."
        fetch=Mock(side_effect=old_fetch)
        capture=Mock(return_value={"contacts":[]})
        P.investigate(customer,search_fn=lambda *_:[],fetch_fn=fetch,provider_fn=capture,research_context=known)
        raw=capture.call_args.args[0]
        fetch.reset_mock()
        final=example(AIP._codex_schema(CONTACT))
        final["research"]["status"]="completed"
        final["contacts"]=[{"name":"Dana Person","job_title":"Procurement Manager","email":"sales@example.org",
               "source_url":TEAM_URL,"evidence_excerpt":"Dana Person Procurement Manager",
               "source_year":"","source_kind":"official","company_relation":"same_company"},
              {"name":"Pat Buyer","job_title":"Procurement Engineer","email":"",
               "source_url":TEAM_URL,"evidence_excerpt":"Pat Buyer Procurement Engineer",
               "source_year":"","source_kind":"official","company_relation":"same_company"}]
        model=Mock(side_effect=[response(FUNCTION,"a","open_webpage",url=TEAM_URL),emit_final(FUNCTION,final)])
        plan,network_fetch,_=self.plan(CONTACT,raw,model,url=TEAM_URL,body=("<p>"+TEAM+"</p>").encode())
        with patch.object(AIP,"MODE","codex"),patch.object(AIP,"active_profile",return_value=PROFILE), \
             patch.object(AIP.PROFILES,"read",return_value={}),patch.object(AIP,"require_provider_enabled"), \
             patch("quickemailverification_service.require_provider_context"),ENTRY.isolated_plan(plan):
            out=P.investigate(customer,search_fn=lambda *_:[],fetch_fn=fetch,
                provider_fn=AIP.discover_procurement_contacts,research_context=known)
        self.assertEqual(out["ai_fallback_status"],"completed")
        self.assertEqual({x["name"] for x in out["findings"]},{"Dana Person","Pat Buyer"})
        self.assertTrue(all(not x.get("email") for x in out["findings"]))
        self.assertNotIn(TEAM_URL,[x.args[0] for x in fetch.call_args_list])
        network_fetch.fetch.assert_called_once()
