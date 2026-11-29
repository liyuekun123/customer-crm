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
from postgres_procurement_admission import ROLE, GRANTS, admit_selected, preflight_isolated, install_result_guard, run_selected_isolated, ResultRepository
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
