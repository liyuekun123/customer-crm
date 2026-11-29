"""AG-06 isolated evidence tests, entirely synthetic."""
import base64
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock

from agent_contracts import canonical, Status
from agent_evidence import EvidenceLedger, EvidenceError, TargetAttestation, ScopeAttestation, existing_material_review
from test_agent_research_loop import req, build_tools, response
from test_agent_knowledge_tools import fixture, gateway, row
from test_agent_web_tools import URL, page
from test_agent_provider_adapter import FUNCTION, emit_final
from agent_research_loop import ResearchLoop


def att(r,domain="synthetic.example",country=""):
    return TargetAttestation(r.logical_request_id,r.owner_user_id,r.customer_id,
                             domain,True,"synthetic_identity_proof",country)


def proof(r,ref,text,scope,*,contact=None,grade=None,expired=False):
    return ScopeAttestation(r.logical_request_id,r.customer_id,r.owner_user_id,ref,
        hashlib.sha256(text.encode()).hexdigest(),scope,"synthetic-proof",
        (datetime.now(timezone.utc)+timedelta(days=-1 if expired else 1)).isoformat(),
        contact,grade)


def claim(eid,text,scope,quote,**kw):
    return {"evidence_ids":[eid],"claim":text,"scope":scope,"quotes":[{"evidence_id":eid,"excerpt":quote}],
            "claim_kind":"buyer_fact","requested_status":"confirmed_fact","model_confidence":0.99,**kw}


class AgentEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder=Path(self.tmp.name)
        self.r=req()
        self.tools,self.backend,self.fetch=build_tools(self.r)
        self.fetch.fetch.return_value=page(body=b"<p>Synthetic Buyer manufactures PVC compounds.</p><p>Outdoor applications.</p>")
        self.count=0

    def ledger(self,**kw):
        self.count+=1
        folder=self.folder/str(self.count)
        folder.mkdir()
        return EvidenceLedger(folder,self.r,**{"authorize":lambda *a:True,
            "attestation":att(self.r),"review":lambda *a:"supports","review_revision":"synthetic-review-v1",
            "catalogue":self.tools.knowledge.snapshot.data["products"],**kw})

    def original(self,ledger,url=URL):
        web=self.tools.web
        out=web.open_webpage(url)
        records=ledger.collect("open_webpage","call-web",out,web=web)
        return out["source_id"],records,out

    def test_official_original_provenance_and_semantic_review(self):
        l=self.ledger()
        eid,records,out=self.original(l)
        result,c=l.assess(claim(eid,"Manufactures PVC compounds","business","manufactures PVC compounds"),records)
        self.assertEqual(c.support_status,"confirmed_fact")
        self.assertTrue(result["claim_confirmed"])
        self.assertEqual(records[eid]["source_type"],"official_original")
        self.assertEqual(records[eid]["target_id"],self.r.customer_id)
        self.assertEqual(records[eid]["tool_call_id"],"call-web")
        self.assertEqual(l.read(eid)["record"]["content_sha256"],out["content_sha256"])
        self.assertEqual(base64.b64decode(l.read(eid)["raw_base64"]),self.fetch.fetch.return_value.body)

    def test_pvc_business_not_procurement_grade_or_category(self):
        l=self.ledger()
        eid,records,_=self.original(l)
        for scope in ("procurement_category","procurement_grade","employment","email"):
            result,c=l.assess(claim(eid,"Currently purchases MCA/APP",scope,"manufactures PVC compounds",
                grade="MCA",contact_id="CON-SYN"),records)
            self.assertNotEqual(c.support_status,"confirmed_fact")
            self.assertFalse(result["claim_confirmed"])
        l2=self.ledger(review=lambda *a:"inference")
        eid,records,_=self.original(l2)
        _,c=l2.assess(claim(eid,"May need weathering additives","application","Outdoor applications.",
                           claim_kind="hypothesis",requested_status="supported_inference"),records)
        self.assertEqual(c.support_status,"supported_inference")

    def test_model_confidence_and_unopened_snippet_not_fact(self):
        l=self.ledger()
        output=self.tools.web.web_search("Synthetic Buyer")
        rec=l.collect("web_search","search",output)
        eid=next(iter(rec))
        _,c=l.assess(claim(eid,"Buyer purchases PVC","business","Unverified search clue"),rec)
        self.assertNotEqual(c.support_status,"confirmed_fact")
        self.assertEqual(rec[eid]["verification_status"],"unopened_hint")
        l2=self.ledger(review=None,review_revision=None)
        eid,records,_=self.original(l2)
        _,c=l2.assess(claim(eid,"PVC manufacturer","business","manufactures PVC compounds"),records)
        self.assertEqual(c.support_status,"hypothesis")
        self.assertEqual(c.verification["semantic_review"],"not_assessed")

    def test_mixed_scope_review_requires_support_from_eligible_source(self):
        l=self.ledger()
        official,records,_=self.original(l)
        hints=l.collect("web_search","search",self.tools.web.web_search("Synthetic Buyer"))
        hint=next(iter(hints))
        records.update(hints)
        args=claim(official,"Manufactures PVC","business","manufactures PVC compounds")
        args["evidence_ids"].append(hint)
        args["quotes"].append({"evidence_id":hint,"excerpt":"Unverified search clue"})
        _,ambiguous=l.assess(args,records)
        self.assertNotEqual(ambiguous.support_status,"confirmed_fact")
        l.review=lambda *a:{"decision":"supports","supporting_evidence_ids":[hint]}
        _,unsupported=l.assess(args,records)
        self.assertNotEqual(unsupported.support_status,"confirmed_fact")
        l.review=lambda *a:{"decision":"supports","supporting_evidence_ids":[official]}
        _,supported=l.assess(args,records)
        self.assertEqual(supported.support_status,"confirmed_fact")

    def test_legacy_history_not_current_buyer_fact(self):
        legacy={"customer_id":self.r.customer_id,"owner_user_id":self.r.owner_user_id,
                "source_company":"LUOKE","historical_only":True,"summary":"2024 PVC and engineering plastics inquiry",
                "observed_at":"2024-01-01","source_ref":"legacy:synthetic"}
        _,a,s=fixture(self.r,legacy_evidence=[legacy])
        k=gateway(self.r,a,s)
        l=self.ledger()
        out=k.invoke("read_customer_context",{"sections":["legacy"]})
        rec=l.collect("read_customer_context","legacy",out,knowledge=k)
        eid=next(iter(rec))
        _,old=l.assess(claim(eid,"Historical PVC inquiry","historical_demand","PVC and engineering plastics",
                            requested_status="historical_fact"),rec)
        self.assertEqual(old.support_status,"historical_fact")
        for scope in ("application","procurement_category","procurement_grade"):
            _,c=l.assess(claim(eid,"Currently buys MCA",scope,"PVC and engineering plastics",grade="MCA"),rec)
            self.assertNotEqual(c.support_status,"confirmed_fact")

    def test_same_name_other_domain_and_country_conflict(self):
        l=self.ledger(attestation=att(self.r,"other.example"))
        eid,records,_=self.original(l)
        _,c=l.assess(claim(eid,"Manufactures PVC","business","manufactures PVC compounds"),records)
        self.assertNotEqual(c.support_status,"confirmed_fact")
        self.assertIn("not_bound_official_domain",records[eid]["conflicts"])
        jp="https://synthetic.jp/"
        self.fetch.fetch.return_value=page(url=jp,body=b"<p>Synthetic Buyer, Tokyo Japan. PVC compounds.</p>")
        l2=self.ledger(attestation=att(self.r,"synthetic.jp","South Korea"))
        eid,records,_=self.original(l2,url=jp)
        self.assertIn("official_country_identity_conflict",records[eid]["conflicts"])
        _,c=l2.assess(claim(eid,"Korean manufacturer","business","PVC compounds"),records)
        self.assertNotEqual(c.support_status,"confirmed_fact")

    def test_invalid_source_ids_quotes_and_integrity(self):
        l=self.ledger()
        eid,records,out=self.original(l)
        _,c=l.assess(claim("f"*64,"Unknown","business","unavailable"),records)
        self.assertEqual(c.support_status,"unknown")
        _,c=l.assess(claim(eid,"Unsupported","business","purchases APP"),records)
        self.assertEqual(c.support_status,"unknown")
        self.assertEqual(c.verification["invalid_quotes"],[eid])
        with self.assertRaisesRegex(EvidenceError,"original_integrity_mismatch"):
            l.collect("open_webpage","modified",dict(out,excerpt="incorrect quote"),web=self.tools.web)
        path=l.root/(eid+".json")
        payload=json.loads(path.read_text())
        payload["payload"]["text"]="changed"
        path.write_text(json.dumps(payload))
        with self.assertRaisesRegex(EvidenceError,"evidence_integrity_mismatch"):
            l.read(eid,expected=records[eid])

    def test_full_original_beyond_excerpt_and_durable_reopen(self):
        raw=b"<p>"+b"A"*11000+b" Tail evidence.</p>"
        self.fetch.fetch.return_value=page(body=raw)
        l=self.ledger()
        eid,rec,out=self.original(l)
        self.assertTrue(out["truncated"])
        self.assertNotIn("Tail evidence",out["excerpt"])
        resumed=EvidenceLedger(l.root.parent,self.r,attestation=att(self.r),
            authorize=lambda *a:True,review=lambda *a:"supports",review_revision="synthetic-review-v1",
            catalogue=self.tools.knowledge.snapshot.data["products"])
        result,_=resumed.assess({"evidence_ids":[eid],"claim":"read original",
                                 "original_offset":11000,"original_length":100},rec)
        self.assertIn("Tail evidence",result["original_text"]["text"])
        self.assertEqual(resumed.read(eid)["raw_base64"],base64.b64encode(raw).decode())
        self.fetch.fetch.assert_called_once()
        self.assertEqual((l.root/(eid+".json")).stat().st_mode & 0o777,0o600)

    def test_catalogue_supplier_grade_not_buyer_purchase_and_alias(self):
        l=self.ledger()
        k=self.tools.knowledge
        out=k.invoke("search_product_catalog",{"query":"UV-531"})
        rec=l.collect("search_product_catalog","catalogue",out,knowledge=k)
        eid=next(iter(rec))
        _,good=l.assess(claim(eid,"We can supply UV-531","supplier_grade","BP-12",
            grade="UV-531",claim_kind="supplier_capability"),rec)
        self.assertEqual(good.support_status,"confirmed_fact")
        _,bad=l.assess(claim(eid,"We can supply unlisted grade","supplier_grade","BP-12",
            grade="MCA",claim_kind="supplier_capability"),rec)
        self.assertNotEqual(bad.support_status,"confirmed_fact")
        _,buyer=l.assess(claim(eid,"Customer buys UV-531","procurement_grade","BP-12",grade="UV-531"),rec)
        self.assertNotEqual(buyer.support_status,"confirmed_fact")

    def test_contact_role_and_email_independent_and_expired(self):
        k=self.tools.knowledge
        out=k.invoke("read_customer_context",{"sections":["recipient"]})
        text=canonical(out["records"][0]["value"])
        p=proof(self.r,"bound_projection:recipient",text,"employment",contact="CON-SYN")
        l=self.ledger(scope_attestations=[p])
        rec=l.collect("read_customer_context","contact",out,knowledge=k)
        eid=next(iter(rec))
        _,role=l.assess(claim(eid,"Contact holds verified role","employment","Synthetic Contact",contact_id="CON-SYN"),rec)
        self.assertEqual(role.support_status,"confirmed_fact")
        _,mail=l.assess(claim(eid,"Email is verified","email","Synthetic Contact",contact_id="CON-SYN"),rec)
        self.assertNotEqual(mail.support_status,"confirmed_fact")
        l2=self.ledger(scope_attestations=[replace(p,valid_until="2000-01-01T00:00:00+00:00")])
        rec2=l2.collect("read_customer_context","contact",out,knowledge=k)
        eid2=next(iter(rec2))
        _,expired=l2.assess(claim(eid2,"Current role","employment","Synthetic Contact",contact_id="CON-SYN"),rec2)
        self.assertNotEqual(expired.support_status,"confirmed_fact")
        l3=self.ledger(review=lambda *a:"contradicts")
        rec3=l3.collect("read_customer_context","contact",out,knowledge=k)
        eid3=next(iter(rec3))
        _,contradicted=l3.assess(claim(eid3,"Still employed","employment","Synthetic Contact",contact_id="CON-SYN"),rec3)
        self.assertEqual(contradicted.support_status,"contradicted")

    def test_buyer_statement_requires_sender_binding_and_specific_grade(self):
        r=self.r
        message="We currently purchase UV-531 for production."
        raw=row(r,body=message,from_addr="buyer@example.test",match_status="matched")
        p=proof(r,raw["source_ref"],message,"procurement_grade",grade="BP-12")
        _,a,s=fixture(r,thread_rows=[raw])
        k=gateway(r,a,s)
        out=k.invoke("read_communication_history",{"thread_id":"THREAD-SYN"})
        self.assertTrue(out["records"][0]["buyer_sender_bound"])
        l=self.ledger(scope_attestations=[p])
        rec=l.collect("read_communication_history","reply",out,knowledge=k)
        eid=next(iter(rec))
        _,good=l.assess(claim(eid,message,"procurement_grade",message,grade="UV-531"),rec)
        self.assertEqual(good.support_status,"confirmed_fact")
        _,bad=l.assess(claim(eid,"Buys MCA","procurement_grade",message,grade="MCA"),rec)
        self.assertNotEqual(bad.support_status,"confirmed_fact")
        _,a,s=fixture(r,thread_rows=[dict(raw,from_addr="other@unrelated.test")])
        k2=gateway(r,a,s)
        out2=k2.invoke("read_communication_history",{"thread_id":"THREAD-SYN"})
        self.assertFalse(out2["records"][0]["buyer_sender_bound"])
        l2=self.ledger(scope_attestations=[p])
        rec2=l2.collect("read_communication_history","reply",out2,knowledge=k2)
        _,bad=l2.assess(claim(next(iter(rec2)),message,"procurement_grade",message,grade="UV-531"),rec2)
        self.assertNotEqual(bad.support_status,"confirmed_fact")

    def test_permission_recheck_and_foreign_snapshot(self):
        allowed=[True]
        l=self.ledger(authorize=lambda *a:allowed[0])
        eid,rec,_=self.original(l)
        allowed[0]=False
        with self.assertRaisesRegex(EvidenceError,"evidence_access_denied"):
            l.read(eid)
        other=req(owner_user_id="OTHER",customer_id="OTHER")
        with self.assertRaisesRegex(EvidenceError,"evidence_identity_binding_invalid"):
            EvidenceLedger(l.root.parent,other,attestation=att(self.r),authorize=lambda *a:True)
        foreign=EvidenceLedger(l.root.parent,other,authorize=lambda *a:True)
        with self.assertRaisesRegex(EvidenceError,"evidence_integrity_mismatch"):
            foreign.read(eid)
        k=self.tools.knowledge
        out=k.invoke("read_customer_context",{"sections":["company"]})
        out["records"][0]["value"]["name"]="Different"
        with self.assertRaisesRegex(EvidenceError,"projection_binding_mismatch"):
            self.ledger().collect("read_customer_context","wrong",out,knowledge=k)

    def test_loop_persists_claims_and_reuses_original(self):
        calls=[]
        def mock(body):
            calls.append(body)
            n=len(calls)
            if n==1:return response(FUNCTION,"a","open_webpage",url=URL)
            if n==2:
                msg=[x for x in body["messages"] if x["role"]=="tool"][-1]
                eid=json.loads(msg["content"])["data"]["source_id"]
                return response(FUNCTION,"b","verify_evidence",**claim(eid,"Makes PVC","business","manufactures PVC compounds"))
            self.assertIn("confirmed_fact",canonical(body))
            return emit_final(FUNCTION,{"summary":"Verified business only; purchase unknown."})
        kwargs={"journal_root":self.folder/"loop","gateway":self.tools,"authorize":lambda *a:True,
            "project_context":lambda _:{"hypothesis":"PVC"},"isolated_test_enabled":True,
            "evidence_attestation":att(self.r),"evidence_review":lambda *a:"supports",
            "evidence_review_revision":"synthetic-review-v1"}
        result=ResearchLoop(mock_transport=mock,**kwargs).run(self.r)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(len(result.research["claims"]),1)
        c=next(iter(result.research["claims"].values()))
        self.assertEqual(c["support_status"],"confirmed_fact")
        replay=Mock()
        again=ResearchLoop(mock_transport=replay,**kwargs).run(self.r)
        self.assertEqual(again.research["claims"],result.research["claims"])
        replay.assert_not_called()
        stale=dict(kwargs,evidence_review_revision="changed")
        self.assertEqual(ResearchLoop(mock_transport=replay,**stale).run(self.r).error_code,"session_binding_changed")
        replay.assert_not_called()

    def test_existing_material_checker_not_replaced(self):
        from types import SimpleNamespace
        from test_agent_knowledge_tools import context
        ctx=context(self.r)
        d=SimpleNamespace(subject="Synthetic",body="We own our factory.",writing_decision={})
        hard,_=existing_material_review(ctx,d)
        self.assertIn("false_manufacturer_identity",hard)

    def test_distinct_verified_scopes_reset_progress_not_repeat_existence_checks(self):
        calls=[]
        def mock(body):
            calls.append(body)
            n=len(calls)
            if n==1:return response(FUNCTION,"a","open_webpage",url=URL)
            if n in (2,3):
                original=[x for x in body["messages"] if x["role"]=="tool"][0]
                eid=json.loads(original["content"])["data"]["source_id"]
                args=claim(eid,"Manufactures PVC","business","manufactures PVC compounds") if n==2 else claim(
                    eid,"Outdoor application","application","Outdoor applications.")
                return response(FUNCTION,str(n),"verify_evidence",**args)
            return emit_final(FUNCTION,{"summary":"Two supported scopes"})
        result=ResearchLoop(journal_root=self.folder/"progress",mock_transport=mock,
            gateway=self.tools,authorize=lambda *a:True,project_context=lambda _:{"context":"synthetic"},
            isolated_test_enabled=True,evidence_attestation=att(self.r),
            evidence_review=lambda *a:"supports",evidence_review_revision="synthetic-v1").run(self.r)
        self.assertEqual(result.status,Status.COMPLETED,result.error_code)
        self.assertEqual(len(result.research["claims"]),2)
        self.assertEqual(result.research["no_progress_rounds"],0)
