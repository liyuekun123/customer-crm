"""Real isolated recovery role: invalid-address decision through replacement readiness."""
import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import secrets
from unittest.mock import patch

from postgres_p3_qev_role_rehearsal import cluster, PG, verify_shape, source_catalog, install_fixture_role, SCHEMA, STAMP, open_runtime
from postgres_qev_gate import READS, RecoveryEvidence, ROLE as WORKER_ROLE
from postgres_p3_qev_role_rehearsal import GRANTS as LEDGER_GRANTS
from postgres_qev_worker import run_isolated
from postgres_qev_recovery import reconcile_invalid, reconcile_recorded, GRANTS
from qev_repository import QEVRepository
import lanjing_qev_contact_recovery as R
import quickemailverification_service as Q
import db

ROLE=RecoveryEvidence.role

def run(admin,root,source):
    from psycopg import errors
    report=verify_shape(admin,extended=True,schema=SCHEMA,keep=True,source_path=source)
    contract,_,_=source_catalog(source_path=source)
    contract["active_task_reservations"]=[{"name":n,"type":"text","pk":int(n=="task_id"),"notnull":True} for n in ("task_id","channel","outbox_id")]
    password=secrets.token_urlsafe(32)
    install_fixture_role(admin,root,password,role=ROLE,grants=GRANTS)
    worker_password=secrets.token_urlsafe(32)
    worker_grants=deepcopy(LEDGER_GRANTS)
    worker_grants["crm_qev_verifications"]["INSERT"]+=",reason,checked_at"
    worker_grants.update({t:{"SELECT":cols} for t,cols in READS.items()})
    install_fixture_role(admin,root,worker_password,role=WORKER_ROLE,grants=worker_grants)
    folder=root/"recovery-intents";folder.mkdir(mode=0o700)
    labels=("ready","waiting","research","protected","excluded","paused","obsolete","sales")
    def addr(label,alt=False):return ("buyer" if alt else "old")+"@"+label+".example.invalid"
    def seed(c,m):
        def ins(t,d):c.execute("INSERT INTO "+t+" ("+",".join(d)+") VALUES ("+",".join([m]*len(d))+")",tuple(d.values()))
        ins("crm_users",dict(id="usr_recovery_fixture",username="recovery_fixture",display_name="Fixture",role="sales"))
        for label in labels:
            ins("customers",dict(id=label,name=label,domain=label+".example.invalid",owner_user_id="usr_recovery_fixture",excluded=int(label=="excluded")))
            ins("contacts",dict(id=label+"-old",customer_id=label,email=addr(label),name="Old Buyer",source="fixture",verify_result="通过",email_mx=1,verified_at=STAMP))
            ins("crm_qev_verifications",dict(email=addr(label),status="blocked",verdict="invalid",checked_at=STAMP,updated_at=STAMP,reason="fixture_invalid"))
            if label in ("ready","waiting","protected","sales"):
                a="sales@sales.example.invalid" if label=="sales" else addr(label,True)
                ins("contacts",dict(id=label+"-alt",customer_id=label,email=a,name="Fixture Buyer",role="Purchasing Manager",source="fixture",verify_result="通过",email_mx=1,verified_at=STAMP))
                if label!="waiting":
                    ins("crm_qev_verifications",dict(email=a,status="passed",verdict="valid",safe_to_send=1,accept_all=0,disposable=0,checked_at=STAMP,updated_at=STAMP,valid_until="2026-12-14 00:00:00"))
        ins("email_outbox",dict(id="protected-draft",customer_id="protected",to_addr=addr("protected"),status="approved",created_at=STAMP))
        ins("tasks",dict(id="paused-task",customer_id="paused",status="open",note="【连续邮箱满：暂停自动联系人背调】fixture"))
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
        seed(admin,"%s")
    checks=0
    with closing(db.get_conn(str(root/"recovery.sqlite"))) as local:
        db.init_db(local);Q.ensure_schema(local);R.ensure_schema(local);seed(local,"?");local.commit()
        with patch.dict(os.environ,{"CRM_DB_ENGINE":"postgresql",Q.KEY_ENV:"synthetic-only"}),patch.object(Q,"required",return_value=True),patch.object(Q,"_now",return_value=datetime.fromisoformat(STAMP)),patch.object(R,"nowstr",return_value=STAMP),patch.object(R,"later",return_value="2026-11-30 10:20:00"),open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=contract,max_size=1) as pool:
            # Seed separately to exercise obsolete original verdict.
            with pool.transaction() as c:
                assert R.backfill_invalid(c,repository=QEVRepository(c,dialect="postgresql"))["created"]==len(labels)
            assert R.backfill_invalid(local)["created"]==len(labels);local.commit();checks+=1
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.crm_qev_verifications SET status='passed',verdict='valid' WHERE email=%s",(addr("obsolete"),))
            local.execute("UPDATE crm_qev_verifications SET status='passed',verdict='valid' WHERE email=?",(addr("obsolete"),));local.commit()
            with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")),patch.object(Q,"_default_transport",side_effect=AssertionError("Real provider")):
                result=reconcile_invalid(pool,configured_path=folder)
            expected=R.reconcile(local,seed=False);local.commit()
            assert result["created"]==0 and result["processed"]==expected["processed"]==7
            checks+=1
            states={"ready":"ready_for_draft","waiting":"verifying_email","research":"researching","protected":"existing_email_protected","excluded":"needs_human","paused":"needs_human","obsolete":"completed","sales":"researching"}
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                for label,state in states.items():
                    pg=R.customer_snapshot(c,label,repository=repo)[0];sq=R.customer_snapshot(local,label)[0]
                    assert pg["state"]==sq["state"]==state,(label,pg,sq)
                    assert pg["last_reason"]==sq["last_reason"] and pg["selected_contact_id"]==sq["selected_contact_id"] and pg["candidates_checked"]==sq["candidates_checked"],(label,pg,sq)
                    checks+=2
                assert repo.query("verification",addr("waiting",True)).fetchone()["status"]=="queued";checks+=1
                assert repo.query("recovery_research_state","sales").fetchone()["status"]=="deferred";checks+=1
                assert repo.query("recovery_research_state","research").fetchone()["status"]=="deferred";checks+=1
            # Independent real PG QEV role executes original shared worker,
            # including paid claim and immutable evidence (synthetic transport).
            with open_runtime(postgres_root=root,postgres_role=WORKER_ROLE,postgres_password=worker_password,postgres_schema_contract=contract,max_size=1) as worker:
                outcome=run_isolated(worker,configured_path=folder,limit=1,only_email=addr("waiting",True),
                    mx_resolver=lambda _:("ok",1),
                    transport=lambda email,key:{"success":True,"email":email,"result":"valid","safe_to_send":True,"accept_all":False,"disposable":False,"role":False,"reason":"fixture"})
                assert outcome["verified"]==1 and outcome["api_calls"]==1;checks+=1
            with patch.object(R,"nowstr",return_value="2026-11-30 10:21:00"):
                reconcile_invalid(pool,configured_path=folder)
            with pool.transaction(read_only=True) as c:
                assert R.customer_snapshot(c,"waiting",repository=QEVRepository(c,dialect="postgresql"))[0]["state"]=="ready_for_draft";checks+=1
            # Reconciliation must not reset an existing research cooldown.
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                before=R.customer_snapshot(c,"research",repository=repo)[0]
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.crm_procurement_research SET status='deferred',next_due_at='2026-12-01 12:00:00' WHERE customer_id='research'")
            with patch.object(R,"nowstr",return_value="2026-11-30 10:21:00"):
                reconcile_invalid(pool,configured_path=folder)
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                after=R.customer_snapshot(c,"research",repository=repo)[0]
                assert after["next_worker_at"]=="2026-12-01 12:00:00" and after["research_calls"]==before["research_calls"];checks+=1
            # Failure in a state transition rolls back both job and event.
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET next_worker_at=%s WHERE customer_id='ready'",(STAMP,))
                admin.execute("REVOKE UPDATE (state) ON p3_prospect.crm_contact_recovery_jobs FROM p3_qev_recovery")
            with pool.transaction(read_only=True) as c:
                before=R.customer_snapshot(c,"ready",repository=QEVRepository(c,dialect="postgresql"))
            try:reconcile_invalid(pool,configured_path=folder)
            except PermissionError:checks+=1
            else:raise AssertionError("Missing state privilege swallowed")
            with pool.transaction(read_only=True) as c:
                assert R.customer_snapshot(c,"ready",repository=QEVRepository(c,dialect="postgresql"))==before;checks+=1
            with admin.transaction():
                admin.execute("GRANT UPDATE (state) ON p3_prospect.crm_contact_recovery_jobs TO p3_qev_recovery")
            # Exhaustion is bounded by the original research attempt baseline.
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.crm_procurement_research SET attempt_count=3 WHERE customer_id='research'")
                admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET next_worker_at=%s WHERE customer_id='research'",(STAMP,))
            reconcile_invalid(pool,configured_path=folder)
            with pool.transaction(read_only=True) as c:
                job=R.customer_snapshot(c,"research",repository=QEVRepository(c,dialect="postgresql"))[0]
                assert job["state"]=="needs_human" and job["last_reason"]=="bounded_procurement_research_exhausted" and job["research_calls"]==3;checks+=1
            # Other recovery sources must remain untouched, not be silently
            # treated as obsolete invalid addresses.
            from lanjing_recipient_purpose_recovery import REASON
            from temporary_delivery_policy import RECOVERY_REASON
            with admin.transaction():
                for i,reason in enumerate((REASON,RECOVERY_REASON)):
                    admin.execute("INSERT INTO p3_prospect.crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,next_worker_at,created_at,updated_at) VALUES(%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s)",
                        ("ready","usr_recovery_fixture","ready-old",f"other-{i}@example.invalid",STAMP,reason,STAMP,STAMP,STAMP))
            reconcile_invalid(pool,configured_path=folder)
            with admin.transaction():
                assert admin.execute("SELECT count(*) FROM p3_prospect.crm_contact_recovery_jobs WHERE verification_reason IN (%s,%s) AND state='pending'",(REASON,RECOVERY_REASON)).fetchone()[0]==2;checks+=1
            for sql in ("UPDATE contacts SET email='bad@example.invalid'","UPDATE customers SET excluded=0","UPDATE email_outbox SET status='sent'","INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES('bad@example.invalid','fixture','valid')","DELETE FROM crm_contact_recovery_events","UPDATE crm_procurement_research SET attempt_count=0"):
                try:
                    with pool.transaction() as c:c.execute(sql)
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Unexpected permission "+sql)
            with admin.transaction():
                assert admin.execute("SELECT status FROM p3_prospect.email_outbox WHERE id='protected-draft'").fetchone()[0]=="approved";checks+=1
                assert admin.execute("SELECT count(*) FROM p3_prospect.crm_contact_recovery_jobs").fetchone()[0]==len(labels)+2;checks+=1
            # Existing DSN jobs, recorded by the separate DSN owner. No
            # Invalid verdict or DNC is manufactured from a temporary failure.
            import temporary_delivery_policy as T
            labels2=("full-ready","full-research","full-expired","full-reply","full-paused","full-wait","row-failure","row-success","concurrent")
            def seed_recorded(c,m):
                def ins(t,d):c.execute("INSERT INTO "+t+" ("+",".join(d)+") VALUES ("+",".join([m]*len(d))+")",tuple(d.values()))
                for label in labels2:
                    ins("customers",dict(id=label,name=label,domain=label+".example.invalid",owner_user_id="usr_recovery_fixture"))
                    ins("contacts",dict(id=label+"-old",customer_id=label,email=addr(label),name="Old Buyer",source="fixture",verify_result="通过",email_mx=1,verified_at=STAMP))
                    ins("email_outbox",dict(id=label+"-sent",customer_id=label,to_addr=addr(label),status="sent",sent_at="2026-11-20 10:00:00",created_at="2026-11-20 10:00:00"))
                    at="2026-11-20 11:00:00" if label=="full-expired" else "2026-11-29 11:00:00"
                    ins("email_temporary_delivery_failures",dict(id=label+"-dsn",recipient=addr(label),outbox_id=label+"-sent",status_code="4.2.2",occurred_at=at,imap_folder="INBOX",imap_uid=label,created_at=at))
                    ins("crm_contact_recovery_jobs",dict(customer_id=label,owner_user_id="usr_recovery_fixture",failed_contact_id=label+"-old",failed_email=addr(label),verification_at=at,verification_reason=T.RECOVERY_REASON,state="pending",next_worker_at=STAMP,last_reason="mailbox_full_alternative_contact",created_at=STAMP,updated_at=STAMP))
                    if label in ("full-ready","full-wait"):
                        ins("contacts",dict(id=label+"-alt",customer_id=label,email=addr(label,True),name="New Buyer",role="Purchasing Manager",source="fixture",verify_result="通过",email_mx=1,verified_at=STAMP))
                        if label=="full-ready":
                            ins("crm_qev_verifications",dict(email=addr(label,True),status="passed",verdict="valid",safe_to_send=1,accept_all=0,disposable=0,checked_at=STAMP,updated_at=STAMP,valid_until="2026-12-14 00:00:00"))
                    if label=="full-paused":
                        ins("tasks",dict(id=label+"-task",customer_id=label,status="open",note=T.PAUSE_MARKER+"fixture"))
                    if label=="full-reply":
                        ins("email_inbound",dict(id=label+"-reply",imap_folder="INBOX",imap_uid="999",customer_id=label,from_addr=addr(label),kind="reply",match_status="applied",received_at_bj="2026-11-29 12:00:00"))
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                admin.execute("UPDATE crm_contact_recovery_jobs SET next_worker_at='2027-01-01 00:00:00' WHERE state NOT IN ('completed','needs_human','closed','awaiting_approval')")
                seed_recorded(admin,"%s")
                admin.execute("UPDATE crm_contact_recovery_jobs SET next_worker_at='2027-01-01 00:00:00' WHERE customer_id IN ('row-failure','row-success','concurrent')")
            local.execute("UPDATE crm_contact_recovery_jobs SET next_worker_at='2027-01-01 00:00:00' WHERE state NOT IN ('completed','needs_human','closed','awaiting_approval')")
            seed_recorded(local,"?")
            local.execute("UPDATE crm_contact_recovery_jobs SET next_worker_at='2027-01-01 00:00:00' WHERE customer_id IN ('row-failure','row-success','concurrent')");local.commit()
            with patch.object(T,"now_str",return_value=STAMP):
                out=reconcile_recorded(pool,configured_path=folder,seed=False)
                expected=R.reconcile(local,seed=False);local.commit()
            assert out["processed"]==expected["processed"]==6;checks+=1
            states2={"full-ready":"needs_human","full-research":"researching","full-expired":"needs_human","full-reply":"needs_human","full-paused":"needs_human","full-wait":"verifying_email"}
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                for label,state in states2.items():
                    pg=R.customer_snapshot(c,label,repository=repo)[0];sq=R.customer_snapshot(local,label)[0]
                    assert pg["state"]==sq["state"]==state,(label,pg,sq)
                    assert pg["last_reason"]==sq["last_reason"] and pg["selected_contact_id"]==sq["selected_contact_id"] and pg["candidates_checked"]==sq["candidates_checked"],(label,pg,sq)
                    assert repo.query("verification",addr(label)).fetchone() is None;checks+=3
            with admin.transaction():
                assert admin.execute("SELECT count(*) FROM p3_prospect.contacts WHERE customer_id LIKE 'full-%%' AND is_do_not_send<>0").fetchone()[0]==0;checks+=1
                assert admin.execute("SELECT count(*) FROM p3_prospect.email_outbox WHERE customer_id LIKE 'full-%%' AND status='sent'").fetchone()[0]==6;checks+=1
                admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET next_worker_at=%s WHERE customer_id IN ('row-failure','row-success')",(STAMP,))
            original=R._advance_one
            def fail_one(c,job,**kwargs):
                result=original(c,job,**kwargs)
                if job["customer_id"]=="row-failure":
                    c.execute("UPDATE crm_contact_recovery_jobs SET state=NULL WHERE id=%s",(job["id"],))
                return result
            with patch.object(T,"now_str",return_value=STAMP),patch.object(R,"_advance_one",side_effect=fail_one):
                out=reconcile_recorded(pool,configured_path=folder,seed=False)
            assert out["processed"]==2;checks+=1
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                failed=R.customer_snapshot(c,"row-failure",repository=repo)[0]
                assert failed["state"]=="retry_wait" and failed["last_reason"]=="worker_NotNullViolation";checks+=1
                assert len(failed["history"])==1 and failed["history"][0]["old_state"]=="pending";checks+=1
                assert repo.query("recovery_research_state","row-failure").fetchone() is None;checks+=1
                assert R.customer_snapshot(c,"row-success",repository=repo)[0]["state"]=="researching";checks+=1
            # A permission failure after an actual transition must roll
            # back the batch, not become a row-local retry. Then retry only
            # the known rolled-back row-local failure with the original path.
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET next_worker_at=%s WHERE customer_id='row-failure'",(STAMP,))
            with pool.transaction(read_only=True) as c:
                before=R.customer_snapshot(c,"row-failure",repository=QEVRepository(c,dialect="postgresql"))
            def denied(c,job,**kwargs):
                original(c,job,**kwargs)
                c.execute("UPDATE contacts SET is_do_not_send=1 WHERE customer_id=%s",(job["customer_id"],))
            with patch.object(T,"now_str",return_value=STAMP),patch.object(R,"_advance_one",side_effect=denied):
                try:reconcile_recorded(pool,configured_path=folder,seed=False)
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("System permission failure swallowed")
            with pool.transaction(read_only=True) as c:
                assert R.customer_snapshot(c,"row-failure",repository=QEVRepository(c,dialect="postgresql"))==before;checks+=1
            with patch.object(T,"now_str",return_value=STAMP):
                reconcile_recorded(pool,configured_path=folder,seed=False)
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                assert R.customer_snapshot(c,"row-failure",repository=repo)[0]["state"]=="researching";checks+=1
                assert repo.query("recovery_research_state","row-failure").fetchone()["status"]=="deferred";checks+=1
            # Two independently leased PG sessions race for one due job.
            from concurrent.futures import ThreadPoolExecutor
            from threading import Barrier
            with admin.transaction():
                admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET next_worker_at=%s WHERE customer_id='concurrent'",(STAMP,))
            barrier=Barrier(2)
            with open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=contract,max_size=1) as other:
                def race(p):
                    barrier.wait(timeout=5)
                    return reconcile_recorded(p,configured_path=folder,seed=False)
                with patch.object(T,"now_str",return_value=STAMP),ThreadPoolExecutor(max_workers=2) as executor:
                    f1=executor.submit(race,pool);f2=executor.submit(race,other)
                    results=[f1.result(timeout=25),f2.result(timeout=25)]
            assert sum(r["processed"] for r in results)==1;checks+=1
            with pool.transaction(read_only=True) as c:
                repo=QEVRepository(c,dialect="postgresql")
                job=R.customer_snapshot(c,"concurrent",repository=repo)[0]
                assert job["state"]=="researching" and job["research_calls"]==0 and len(job["history"])==3;checks+=1
            for sql in ("SELECT phone FROM contacts","SELECT profile_md FROM customers"):
                try:
                    with pool.transaction(read_only=True) as c:c.execute(sql)
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Excess read privilege "+sql)
    print(json.dumps({"qev_recovery_role_checks":checks,"ordinary_tables":report["ordinary_tables"],"production_rows_loaded":0,"real_external_calls":0,"full_recovery_ready":False}),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--bin",type=Path,required=True);p.add_argument("--schema-source",type=Path,required=True);a=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:run(admin,root,a.schema_source)
