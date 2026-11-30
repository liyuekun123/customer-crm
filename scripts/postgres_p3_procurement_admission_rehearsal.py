"""Original procurement admission on private real PostgreSQL; synthetic rows only."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
from unittest.mock import patch
from postgres_p3_qev_role_rehearsal import (
    cluster, PG, verify_shape, source_catalog, install_fixture_role, SCHEMA, STAMP, open_runtime)
from postgres_procurement_admission import ROLE, GRANTS, admit_selected, preflight_isolated, install_result_guard, run_selected_isolated, run_batch_isolated, ResultRepository
from postgres_qev_gate import ProcurementAdmissionEvidence
from provider_audit_repository import ProviderAuditRepository
import lanjing_procurement_contact_research_service as PCR
import prospect_procurement_first_v3 as PROC
import db

def run(admin,root,source):
    from psycopg import errors
    from psycopg.types.json import Jsonb
    report=verify_shape(admin,extended=True,schema=SCHEMA,keep=True,source_path=source)
    contract,_,_=source_catalog(source_path=source)
    contract["active_task_reservations"]=[{"name":n,"type":"text","pk":int(n=="task_id"),"notnull":True}
        for n in ("task_id","channel","outbox_id")]
    contract["approval_runtime_config"]=[{"name":n,"type":t,"pk":int(n=="id"),"notnull":True}
        for n,t in (("id","integer"),("configured","boolean"),("payload","jsonb"))]
    config={"version":5,"mode":"mixed","modes":{"email":"per_account","whatsapp":"company",
        "procurement_daily":"per_account","prospect_daily":"company"},
        "defaults":{"email":25,"whatsapp":8,"procurement_daily":12,"prospect_daily":50},"history":[]}
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
        admin.execute("CREATE TABLE approval_runtime_config(id integer PRIMARY KEY CHECK(id=1),configured boolean NOT NULL,payload jsonb NOT NULL)")
        admin.execute("INSERT INTO approval_runtime_config VALUES(1,true,%s)",(Jsonb(config),))
        admin.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES('proc-owner','proc-fixture','Fixture Owner','sales','active')")
        for label in ("valid","invalid","missing"):
            cid="proc-"+label
            pid="prospect-"+label
            domain=label+".example.invalid"
            email="purchase@"+domain
            admin.execute("INSERT INTO customers(id,name,domain,country,owner_user_id,source_primary,source_ref) VALUES(%s,%s,%s,'India','proc-owner','Prospect Discovery',%s)",(cid,"Synthetic "+label,domain,pid))
            admin.execute("INSERT INTO prospect_candidates(id,company_name,domain,crm_customer_id,discovery_status) VALUES(%s,%s,%s,%s,'promoted_to_crm')",(pid,"Synthetic "+label,domain,cid))
            admin.execute("INSERT INTO contacts(id,customer_id,role,email,email_type,source,notes,verify_result,email_mx,verified_at) VALUES(%s,%s,'Procurement department',%s,'general',%s,%s,'通过',1,%s)",
                ("contact-"+label,cid,email,"Agent官网研究:https://"+domain+"/contact","Official purchasing department "+email,STAMP))
            if label!="missing":
                admin.execute("INSERT INTO crm_qev_verifications(email,status,verdict,checked_at,safe_to_send,accept_all,disposable,role_email,updated_at) VALUES(%s,'verified',%s,%s,%s,0,0,1,%s)",
                    (email,label,STAMP,int(label=="valid"),STAMP))
        admin.execute("INSERT INTO customers(id,name,domain,owner_user_id,excluded,source_primary) VALUES('proc-intake','Synthetic Intake','intake.example.invalid','proc-owner',1,'Customer Intake')")
        admin.execute("INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,updated_at) VALUES('proc-intake','pending',%s,%s)",(STAMP,STAMP))
    password=secrets.token_urlsafe(32)
    install_fixture_role(admin,root,password,role=ROLE,grants=GRANTS)
    from postgres_provider_audit import ROLE as AUDIT_ROLE,GRANTS as AUDIT_GRANTS
    audit_password=secrets.token_urlsafe(32)
    install_fixture_role(admin,root,audit_password,role=AUDIT_ROLE,grants=AUDIT_GRANTS)

    from postgres_display_ids import CONTRACT as IDS,install as install_ids
    contract["display_id_counters"]=IDS
    with admin.transaction():
        admin.execute("CREATE ROLE p3_proc_result_guard NOLOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOINHERIT NOBYPASSRLS")
        admin.execute("CREATE ROLE p3_proc_display_allocator NOLOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOINHERIT NOBYPASSRLS")
        install_result_guard(admin,owner="p3_proc_result_guard")
        install_ids(admin,SCHEMA,owner="p3_proc_display_allocator",grantees={ROLE:("contacts",)})
        for label in ("research","stale","uncertain","rollback","identity"):
            name="AO-168" if label=="identity" else "Synthetic "+label+" Polymers Ltd"
            admin.execute("INSERT INTO p3_prospect.customers(id,name,domain,country,owner_user_id,source_primary) VALUES(%s,%s,%s,'India','proc-owner','Prospect Discovery')",("proc-"+label,name,label+".example.com"))
    checks=0
    with patch.dict(os.environ,{"CRM_DB_ENGINE":"postgresql",PROC.FLAG:"1","CRM_PROSPECT_POST_PROMOTION_V3":"1","CRM_SHARED_EVIDENCE_RECOVERY_V1":"1"}), patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")):
        with open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=contract,max_size=2) as pool:
            preflight_isolated(pool);checks+=1
            with pool.procurement_worker_session() as session:
                assert session is not None;checks+=1
                with pool.procurement_worker_session() as competing:
                    assert competing is None;checks+=1
                with session.transaction() as c:
                    repo=ProviderAuditRepository(c,dialect="postgresql")
                    ev=ProcurementAdmissionEvidence(c)
                    a=PROC.assessment(c,"proc-valid",repository=repo,evidence=ev)
                    assert a["state"]=="buyer_route_ready" and a["qev_eligible_email_count"]==1,a;checks+=1
                    early,manual,context=admit_selected(c,"proc-valid",STAMP)
                    assert early["action"]=="reused_verified_buyer_route" and not early["provider_called"] and not manual and context is None;checks+=1
                    row=repo.row("procurement_row","proc-valid")
                    assert row["attempt_count"]==0 and row["status"]=="done";checks+=1
                with session.transaction() as c:
                    repo=ProviderAuditRepository(c,dialect="postgresql")
                    a=PROC.assessment(c,"proc-invalid",repository=repo,evidence=ProcurementAdmissionEvidence(c))
                    assert a["state"]!="buyer_route_ready" and a["qev_eligible_email_count"]==0,a;checks+=1
                    early,manual,context=admit_selected(c,"proc-invalid",STAMP)
                    assert early is None and not manual and context["customer_id"]=="proc-invalid";checks+=1
                    assert context["known_contacts"][0]["email"]=="purchase@invalid.example.invalid";checks+=1
                    assert repo.row("procurement_row","proc-invalid") is None;checks+=1
                    # Original strategy separates a technically verified buyer
                    # route from QEV send eligibility. Missing QEV is not invalid.
                    a=PROC.assessment(c,"proc-missing",repository=repo,evidence=ProcurementAdmissionEvidence(c))
                    assert a["state"]=="buyer_route_ready" and a["qev_eligible_email_count"]==0,a;checks+=1
                    with pool.transaction() as other:
                        try:PCR._admission_and_context(other,dict(repo.row("post_customer","proc-valid")),STAMP,
                            repository=ProviderAuditRepository(other,dialect="postgresql"),budget_for_owner=lambda _: {},
                            evidence=ProcurementAdmissionEvidence(c))
                        except PermissionError:checks+=1
                        else:raise AssertionError("Cross-connection evidence accepted")
                # A caller failure after admission must undo the original schedule write.
                try:
                    with session.transaction() as c:
                        assert admit_selected(c,"proc-missing",STAMP)[0]["action"]=="reused_verified_buyer_route"
                        raise ValueError("fixture rollback")
                except ValueError as exc:
                    assert str(exc)=="fixture rollback";checks+=1
                with session.transaction() as c:
                    assert ProviderAuditRepository(c,dialect="postgresql").row("procurement_row","proc-missing") is None;checks+=1
                with session.transaction() as c:
                    result=admit_selected(c,"proc-intake",STAMP)[0]
                    assert result["action"]=="business_evidence_wait" and result["reason"]=="intake_link_unverified";checks+=1
                    assert c.execute("SELECT stage FROM crm_intake_trial_jobs WHERE customer_id='proc-intake'").fetchone()[0]=="category_evidence_waiting";checks+=1
                with admin.transaction():
                    config["defaults"]["procurement_daily"]=0
                    admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(config),))
                with session.transaction() as c:
                    early,manual,context=admit_selected(c,"proc-invalid",STAMP)
                    assert early["action"]=="deferred" and early["provider_budget"]["reason"]=="daily_budget_exhausted" and context is None;checks+=1
                    assert early["provider_budget"]["max_new_provider_calls"]==0;checks+=1
                    assert ProviderAuditRepository(c,dialect="postgresql").row("procurement_row","proc-invalid")["attempt_count"]==0;checks+=1
                try:
                    with session.transaction() as c:
                        c.execute("UPDATE crm_qev_verifications SET verdict='valid' WHERE email='purchase@invalid.example.invalid'")
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Procurement role could modify QEV verdict")
                try:
                    with session.transaction() as c:
                        c.execute("INSERT INTO email_outbox(id,customer_id,status) VALUES('FORBIDDEN','proc-valid','draft')")
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Procurement role could write email")
            with pool.procurement_worker_session() as session:
                assert session is not None;checks+=1
            with admin.transaction():
                config["defaults"]["procurement_daily"]=12
                admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(config),))
            import email_ai_provider as AIP
            def invoke(label,*,fetch=None,provider=None):
                name="Synthetic "+label+" Polymers Ltd"
                address="procurement@"+label+".example.com"
                def source(url):
                    assert url.startswith("https://"+label+".example.com")
                    # No write transaction or contact lock across mock I/O.
                    with closing(PG.connect(root)) as observer:
                        with observer.transaction():
                            observer.execute("LOCK TABLE p3_prospect.contacts IN EXCLUSIVE MODE NOWAIT")
                    return name+"\nContact us\nPurchasing department: "+address
                return run_selected_isolated(pool,"proc-"+label,STAMP,
                    search_fn=lambda *_:[],fetch_fn=fetch or source,
                    provider_fn=provider or (lambda _:{"contacts":[]}))
            out=invoke("research")
            assert out["action"]=="done" and out["new_contact_candidates"]>=1 and not out["sent"],out;checks+=1
            with admin.transaction():
                row=admin.execute("SELECT id,verify_result,verified_at,email_mx,is_do_not_send FROM p3_prospect.contacts WHERE customer_id='proc-research' AND email='procurement@research.example.com'").fetchone()
                assert row[0].startswith("CON-") and tuple(row[1:])==("待核验",None,None,0),row;checks+=1
                record=admin.execute("SELECT status,attempt_count,findings_json,queries_json FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-research'").fetchone()
                assert record[:2]==("done",1) and json.loads(record[2]) and json.loads(record[3]);checks+=1
            def stale(url):
                with admin.transaction():
                    admin.execute("UPDATE p3_prospect.customers SET name='Changed identity' WHERE id='proc-stale'")
                return "Synthetic stale Polymers Ltd Purchasing department: procurement@stale.example.com"
            assert invoke("stale",fetch=stale)["action"]=="superseded";checks+=1
            with admin.transaction():
                assert not admin.execute("SELECT 1 FROM p3_prospect.contacts WHERE customer_id='proc-stale'").fetchone();checks+=1
            def uncertain(_):
                raise AIP.ProviderResultUncertain("synthetic uncertain")
            out=invoke("uncertain",fetch=lambda _:"",provider=uncertain)
            assert out["action"]=="result_review",out;checks+=1
            assert invoke("uncertain",fetch=lambda _:(_ for _ in ()).throw(AssertionError("unexpected retry")))["action"]=="requires_reconciliation";checks+=1
            with admin.transaction():
                row=admin.execute("SELECT status,next_due_at,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-uncertain'").fetchone()
                assert tuple(row)==("result_review",None,1);checks+=1
                before=admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='contacts'").fetchone()[0]
            original=ResultRepository._lookup
            def fail_finish(self,key,*args):
                if key=="research_finish":raise RuntimeError("fixture result persistence failure")
                return original(self,key,*args)
            with patch.object(ResultRepository,"_lookup",fail_finish):
                try:invoke("rollback")
                except RuntimeError as exc:assert str(exc)=="fixture result persistence failure";checks+=1
                else:raise AssertionError("Partial result accepted")
            with admin.transaction():
                assert not admin.execute("SELECT 1 FROM p3_prospect.contacts WHERE customer_id='proc-rollback'").fetchone();checks+=1
                assert admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='contacts'").fetchone()[0]==before;checks+=1
                assert admin.execute("SELECT status,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-rollback'").fetchone()[:]==("running",1);checks+=1
            assert invoke("rollback")["action"]=="requires_reconciliation";checks+=1
            assert invoke("identity",fetch=lambda _:"")["action"]=="identity_hold";checks+=1
            with admin.transaction():
                assert admin.execute("SELECT attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-identity'").fetchone()[0]==0;checks+=1
            for sql in ("UPDATE customers SET name='FORBIDDEN' WHERE id='proc-research'",
                        "UPDATE contacts SET verify_result='通过' WHERE customer_id='proc-research'",
                        "INSERT INTO contacts(id,customer_id,email,verify_result,is_primary,is_fallback,is_do_not_send) VALUES('FORBIDDEN','proc-research','fake@example.com','通过',0,0,0)",
                        "SELECT allocate_display_id('email_outbox')"):
                try:
                    with pool.transaction() as c:c.execute(sql)
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Procurement role escaped "+sql)
            # Batch exercises the real restricted Worker role, not admin SQL.
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.customers SET status='暂停'")
                for label in ("manual","urgent","auto","completed","no-call","reserved"):
                    cid="batch-"+label
                    status="待开发" if label in ("manual","urgent","auto") else "暂停"
                    admin.execute("INSERT INTO p3_prospect.customers(id,name,domain,status,country,owner_user_id,excluded,created_at) VALUES(%s,%s,%s,%s,'India','proc-owner',0,%s)",
                        (cid,"Synthetic "+label+" Polymers Ltd",label+".example.com",status,STAMP))
                    if label!="auto":
                        rstatus="running" if label in ("completed","no-call") else "deferred"
                        due="2027-01-01 00:00:00" if label=="reserved" else STAMP
                        admin.execute("INSERT INTO p3_prospect.crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at) VALUES(%s,%s,%s,1,%s,%s,%s,%s)",
                            (cid,PCR.VERSION,rstatus,due,"manual_budget_reserved" if label=="reserved" else None,STAMP,STAMP))
                admin.execute("INSERT INTO p3_prospect.crm_manual_buyer_research(customer_id,requested_by,requested_at,last_requested_at,previous_research_attempts,state,updated_at) VALUES('batch-manual','proc-owner',%s,%s,1,'research',%s)",(STAMP,STAMP,STAMP))
                admin.execute("INSERT INTO p3_prospect.crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,research_attempts_at_start,created_at,updated_at) VALUES('batch-urgent','proc-owner','fixture-contact','invalid@urgent.example.com',%s,'fixture','researching',1,%s,%s)",(STAMP,STAMP,STAMP))
                for label,status,source,receipt in (("completed","completed","new_codex_execution","fixture-receipt"),("no-call","failed","deduplicated_no_call",None)):
                    admin.execute("INSERT INTO p3_prospect.provider_call_audit(id,customer_id,task_name,prompt_version,provider_mode,status,skill_routing_version,started_at,receipt_source,receipt_id) VALUES(%s,%s,'discover_procurement_contacts_v1','fixture','codex',%s,'fixture',%s,%s,%s)",
                        ("batch-audit-"+label,"batch-"+label,status,STAMP,source,receipt))
            seen=[]
            def batch_fetch(url):
                host=url.split("/")[2]
                label=host.split(".")[0]
                assert label in ("manual","urgent","auto"),url
                seen.append(label)
                # Original Worker lease remains held during external-shaped work.
                with pool.procurement_worker_session() as other:
                    assert other is None
                return "Synthetic "+label+" Polymers Ltd Contact us Purchasing department: procurement@"+host
            def batch(limit=1):
                with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING"}):
                    return run_batch_isolated(pool,limit=limit,current=STAMP,search_fn=lambda *_:[],
                        fetch_fn=batch_fetch,provider_fn=lambda _:{"contacts":[]})
            outcome=batch(9)
            assert [r["customer_id"] for r in outcome["results"]]==["batch-manual","batch-urgent"],outcome;checks+=1
            assert all(r["action"]=="done" for r in outcome["results"]),outcome;checks+=1
            assert set(seen)=={"manual","urgent"};checks+=1
            assert outcome["released_reservations"]==1;checks+=1
            recover={r["customer_id"]:r["reason"] for r in outcome["startup_recovery"]}
            assert recover["proc-rollback"]=="interrupted_execution_requires_reconciliation";checks+=1
            assert recover["batch-completed"]=="completed_receipt_requires_review";checks+=1
            assert recover["batch-no-call"]=="interrupted_requeued";checks+=1
            with admin.transaction():
                assert admin.execute("SELECT status,next_due_at,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-rollback'").fetchone()[:]==("result_review",None,1);checks+=1
                assert admin.execute("SELECT status,last_error FROM p3_prospect.crm_procurement_research WHERE customer_id='batch-completed'").fetchone()[:]==("result_review","completed_receipt_requires_review:fixture-receipt");checks+=1
                assert admin.execute("SELECT status,next_due_at,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id='batch-no-call'").fetchone()[:]==("deferred",STAMP,1);checks+=1
                assert admin.execute("SELECT last_error,next_due_at FROM p3_prospect.crm_procurement_research WHERE customer_id='batch-reserved'").fetchone()[:]==("manual_reservation_removed",STAMP);checks+=1
                assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE field='procurement_research_recovery'").fetchone()[0]>=3;checks+=1
            out=batch()
            assert out["results"][0]["customer_id"]=="batch-auto" and out["results"][0]["action"]=="done",out;checks+=1
            assert not out["startup_recovery"] and out["released_reservations"]==0;checks+=1
            assert batch()["results"][0]["action"]=="idle";checks+=1
            with pool.transaction(read_only=True) as c:
                from approval_repository import PostgresApprovalRepository
                store=PostgresApprovalRepository(c)
                try:store.lock()
                except PermissionError:checks+=1
                else:raise AssertionError("Procurement capacity projection acquired approval lock")
            with pool.transaction() as c:
                try:PostgresApprovalRepository(c)
                except PermissionError:checks+=1
                else:raise AssertionError("Procurement capacity projection accepted write transaction")
            with admin.transaction():
                admin.execute("DELETE FROM p3_prospect.provider_call_audit WHERE id IN ('batch-audit-completed','batch-audit-no-call')")
            with admin.transaction():
                admin.execute("REVOKE SELECT (payload) ON p3_prospect.approval_runtime_config FROM p3_procurement_admission")
            try:preflight_isolated(pool)
            except PermissionError:checks+=1
            else:raise AssertionError("Missing configuration grant accepted")
            with admin.transaction():
                admin.execute("GRANT SELECT (payload) ON p3_prospect.approval_runtime_config TO p3_procurement_admission")
            preflight_isolated(pool);checks+=1
            with pool.transaction(read_only=True) as c:
                assert not any(c.execute("SELECT rolsuper,rolcreaterole,rolcreatedb,rolbypassrls,rolinherit FROM pg_roles WHERE rolname=current_user").fetchone());checks+=1
            # Original Provider routing, real PG audit, synthetic transport.
            import httpx
            import provider_profiles as PROFILES
            import postgres_procurement_provider as BRIDGE
            from postgres_recovery_provider import Fixture
            from contextlib import ExitStack
            import account_limit_config as LIMIT
            from postgres_procurement_admission import budget_for_owner
            settings=root/"procurement_provider_settings.json"
            external=PROFILES.save(settings,{"name":"Procurement fixture","model":"fixture-model","base_url":"https://example.invalid/v1","api_key":"synthetic-key"})
            PROFILES.configure_task_routes(settings,{"simple":[external],"reasoning":["codex",external]},True)
            stamp=PCR.now_str()
            with admin.transaction():
                for label in ("routed","interrupted","corrupt-checkpoint","unknown-provider","quota-provider"):
                    admin.execute("INSERT INTO p3_prospect.customers(id,name,domain,country,owner_user_id,source_primary,status) VALUES(%s,%s,%s,'India','proc-owner','Prospect Discovery','暂停')",
                        ("proc-"+label,"Synthetic "+label+" Polymers Ltd",label+".example.com"))
            mode=["success"];calls=[]
            def response(request):
                route=request.url.path.rsplit("/",1)[-1];calls.append(route)
                with closing(PG.connect(root)) as observer:
                    with observer.transaction():
                        observer.execute("LOCK TABLE p3_prospect.contacts IN EXCLUSIVE MODE NOWAIT")
                if mode[0]=="unknown":return httpx.Response(503,json={"error":"synthetic unknown"})
                if mode[0]=="quota":return httpx.Response(429,json={"error":"synthetic quota"})
                return httpx.Response(200,json={"summary":"Fixture research","searched_channels":[],"contacts":[],"limitations":[],
                    "research":{"status":"unavailable","strategy":"fixture","sources":[],"conflicts":[],"limitations":[]}})
            with open_runtime(postgres_root=root,postgres_role=AUDIT_ROLE,postgres_password=audit_password,postgres_schema_contract=contract,max_size=1) as audit_pool,ExitStack() as stack:
                for k,v in (("RUNTIME_SETTINGS_PATH",settings),("MODE","codex"),("MODEL","fixture-model"),("CODEX_CWD",str(root))):
                    stack.enter_context(patch.object(AIP,k,v))
                stack.enter_context(patch.object(AIP,"resolve_codex_bin",return_value="/nonexistent/fixture-codex"))
                fixture=Fixture(root,audit_pool,httpx.MockTransport(response))
                def routed(label):
                    return run_selected_isolated(pool,"proc-"+label,stamp,search_fn=lambda *_:[],
                        fetch_fn=lambda _:"",provider_fixture=fixture)
                original_generate=BRIDGE.generate
                replay_checks=[]
                def replay(*args):
                    before=len(calls)
                    first=original_generate(*args)
                    assert len(calls)==before+1
                    second=original_generate(*args)
                    assert first==second and len(calls)==before+1
                    changed={**args[-1],"research_objective":"changed fixture input"}
                    try:original_generate(*args[:-1],changed)
                    except AIP.ProviderResultUncertain:pass
                    else:raise AssertionError("Changed attempt input accepted")
                    assert len(calls)==before+1
                    replay_checks.append(True)
                    return first
                with patch.object(BRIDGE,"generate",replay):
                    out=routed("routed")
                assert out["action"]=="retry" and replay_checks==[True],out;checks+=1
                assert calls==["codex"],calls;checks+=1
                result=BRIDGE.inspect_completed(fixture,"proc-routed","proc-owner",1,stamp)
                audit=result["_provider_audit"]
                assert audit["provider_profile_id"]=="codex" and audit["synthetic_fixture"];checks+=1
                with admin.transaction():
                    row=admin.execute("SELECT customer_id,task_name,status,receipt_source,skill_routing_json FROM p3_prospect.provider_call_audit WHERE id=%s",(audit["audit_id"],)).fetchone()
                    assert tuple(row[:4])==("proc-routed",BRIDGE.TASK,"completed","synthetic_fixture");checks+=1
                    assert json.loads(row[4])["procurement_budget_owner"]=="proc-owner";checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_prospect.provider_call_audit WHERE customer_id='proc-routed'").fetchone()[0]==1;checks+=1
                with pool.transaction(read_only=True) as c:
                    assert budget_for_owner(c,stamp,"proc-owner")["new_or_uncertain_calls"]==1;checks+=1
                # Simulate failure after confirmed model completion but before
                # business result persistence. Receipt must survive the rollback.
                with patch.object(ResultRepository,"_lookup",fail_finish):
                    try:routed("interrupted")
                    except RuntimeError as exc:assert str(exc)=="fixture result persistence failure";checks+=1
                    else:raise AssertionError("Partial procurement result accepted")
                assert BRIDGE.inspect_completed(fixture,"proc-interrupted","proc-owner",1,stamp)["_provider_audit"]["audit_persisted"];checks+=1
                before=len(calls)
                assert routed("interrupted")["action"]=="requires_reconciliation" and len(calls)==before;checks+=1
                with admin.transaction():
                    admin.execute("UPDATE p3_prospect.customers SET status='暂停'")
                def unexpected(*_):raise AssertionError("Unexpected external call during completed checkpoint recovery")
                with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING"}):
                    recovered=run_batch_isolated(pool,current=stamp,search_fn=unexpected,fetch_fn=unexpected,provider_fixture=fixture)
                    assert any(r["customer_id"]=="proc-interrupted" and r["reason"]=="completed_checkpoint_reused" and not r["provider_called"] for r in recovered["startup_recovery"]),recovered;checks+=1
                    assert len(calls)==before;checks+=1
                    with admin.transaction():
                        assert admin.execute("SELECT status,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-interrupted'").fetchone()[:]==("retry",1);checks+=1
                        assert admin.execute("SELECT count(*) FROM p3_prospect.provider_call_audit WHERE customer_id='proc-interrupted'").fetchone()[0]==1;checks+=1
                        assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id='proc-interrupted' AND reason LIKE 'completed_checkpoint_reused%%'").fetchone()[0]==1;checks+=1
                    again=run_batch_isolated(pool,current=stamp,search_fn=unexpected,fetch_fn=unexpected,provider_fixture=fixture)
                    assert not again["startup_recovery"] and len(calls)==before;checks+=1

                with patch.object(ResultRepository,"_lookup",fail_finish):
                    try:routed("corrupt-checkpoint")
                    except RuntimeError as exc:assert str(exc)=="fixture result persistence failure";checks+=1
                    else:raise AssertionError("Partial result accepted")
                path=BRIDGE.receipt_path(fixture,"proc-corrupt-checkpoint",1,stamp)
                cp=path/"research_checkpoint.json"
                envelope=BRIDGE.RECEIPTS._read_json(cp)
                envelope["data"]["result"]["findings"]=[{"name":"UNVERIFIED"}]
                BRIDGE.RECEIPTS._write_atomic(cp,BRIDGE.RECEIPTS._json_bytes(envelope))
                before=len(calls)
                with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING"}):
                    recovered=run_batch_isolated(pool,current=stamp,search_fn=unexpected,fetch_fn=unexpected,provider_fixture=fixture)
                    assert any(r["customer_id"]=="proc-corrupt-checkpoint" and r["reason"]=="completed_receipt_requires_review" for r in recovered["startup_recovery"]),recovered;checks+=1
                assert len(calls)==before;checks+=1
                with admin.transaction():
                    assert admin.execute("SELECT status,next_due_at FROM p3_prospect.crm_procurement_research WHERE customer_id='proc-corrupt-checkpoint'").fetchone()[:]==("result_review",None);checks+=1
                    assert not admin.execute("SELECT 1 FROM p3_prospect.contacts WHERE customer_id='proc-corrupt-checkpoint'").fetchone();checks+=1
                # Unknown transport must not fallback or re-execute.
                mode[0]="unknown"
                out=routed("unknown-provider")
                assert out["action"]=="result_review",out;checks+=1
                before=len(calls)
                assert routed("unknown-provider")["action"]=="requires_reconciliation" and len(calls)==before;checks+=1
                path=BRIDGE.receipt_path(fixture,"proc-unknown-provider",1,stamp)
                assert BRIDGE.RECEIPTS._read_json(path/"state.json")["status"]=="uncertain";checks+=1
                # Genuine 429 can use the original configured fallback, never
                # pretend that an ambiguous 503 is a safe quota refusal.
                mode[0]="quota"
                before=len(calls)
                out=routed("quota-provider")
                assert out["action"]=="deferred",out;checks+=1
                assert calls[before:]==["codex",external],calls;checks+=1
                path=BRIDGE.receipt_path(fixture,"proc-quota-provider",1,stamp)
                assert BRIDGE.RECEIPTS._read_json(path/"state.json")["status"]=="quota_refused";checks+=1
                # The original completed receipt audit remains intact.
                with admin.transaction():
                    admin.execute("DELETE FROM p3_prospect.provider_prompt_context_audit WHERE audit_id IN (SELECT id FROM p3_prospect.provider_call_audit WHERE customer_id LIKE 'proc-%')")
                    admin.execute("DELETE FROM p3_prospect.provider_call_audit WHERE customer_id LIKE 'proc-%'")
        assert pool._pool.closed;checks+=1
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
        assert admin.execute("SELECT count(*) FROM provider_call_audit").fetchone()[0]==0;checks+=1
        assert admin.execute("SELECT count(*) FROM email_outbox").fetchone()[0]==0;checks+=1
    print(json.dumps({"procurement_admission_checks":checks,"production_rows":0,"real_external_calls":0}),flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--schema-source",type=Path,required=True)
    args=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(args.bin) as root,closing(PG.connect(root)) as admin:
        run(admin,root,args.schema_source)

if __name__=="__main__":main()
