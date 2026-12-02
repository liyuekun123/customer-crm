"""Real isolated recovery role: invalid-address decision through replacement readiness."""
import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime,timedelta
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
    from psycopg.types.json import Jsonb
    import account_limit_config as LIMITS
    config={"version":5,"mode":"mixed","modes":{"email":"per_account","whatsapp":"company","procurement_daily":"per_account","prospect_daily":"company"},
            "defaults":{"email":25,"whatsapp":8,"procurement_daily":12,"prospect_daily":50},"history":[]}
    with admin.transaction():
        admin.execute("CREATE TABLE p3_prospect.approval_runtime_config(id integer PRIMARY KEY CHECK(id=1),configured boolean NOT NULL,payload jsonb NOT NULL)")
        admin.execute("INSERT INTO p3_prospect.approval_runtime_config VALUES(1,true,%s)",(Jsonb(config),))
    contract["approval_runtime_config"]=[{"name":n,"type":t,"pk":int(n=="id"),"notnull":True} for n,t in (("id","integer"),("configured","boolean"),("payload","jsonb"))]
    from postgres_recovery_draft_claim import CONTRACT as CLAIM_CONTRACT, GRANTS as CLAIM_GRANTS, claim_isolated
    with admin.transaction():
        admin.execute("""CREATE TABLE p3_prospect.recovery_draft_claims(
            job_id bigint PRIMARY KEY NOT NULL REFERENCES p3_prospect.crm_contact_recovery_jobs(id),customer_id text NOT NULL UNIQUE REFERENCES p3_prospect.customers(id),
            owner_user_id text NOT NULL,claim_token text NOT NULL UNIQUE,
            claimed_at text NOT NULL,snapshot jsonb NOT NULL)""")
    contract["recovery_draft_claims"]=CLAIM_CONTRACT
    from postgres_recovery_draft_claim import ORDINARY_CONTRACT
    with admin.transaction():
        admin.execute("""CREATE TABLE p3_prospect.ordinary_first_touch_claims(
            task_id text PRIMARY KEY NOT NULL REFERENCES p3_prospect.tasks(id),
            customer_id text NOT NULL UNIQUE REFERENCES p3_prospect.customers(id),
            owner_user_id text NOT NULL,contact_id text NOT NULL REFERENCES p3_prospect.contacts(id),
            claim_token text NOT NULL UNIQUE,claimed_at text NOT NULL,snapshot jsonb NOT NULL)""")
    contract["ordinary_first_touch_claims"]=ORDINARY_CONTRACT
    password=secrets.token_urlsafe(32)
    from postgres_recipient_purpose_evidence import READS as PURPOSE_READS
    grants=deepcopy(GRANTS)
    for table,cols in PURPOSE_READS.items():
        ops=grants.setdefault(table,{})
        ops["SELECT"]=",".join(dict.fromkeys((ops.get("SELECT","")+","+cols).strip(",").split(",")))
    install_fixture_role(admin,root,password,role=ROLE,grants=grants)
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
            # Revalidate the actual cancellation successor against original
            # SQLite policy. No writes or dispatch from the evidence port.
            import lanjing_recipient_purpose_recovery as P
            from postgres_recipient_purpose_evidence import PurposeEvidence
            from email_outbox_service import compute_content_hash
            from multi_sales_personal_handoff_m645 import SCHEMA as HANDOFF_SCHEMA
            local.execute(HANDOFF_SCHEMA)
            def purpose_seed(c,m):
                def ins(t,d):c.execute("INSERT INTO "+t+" ("+",".join(d)+") VALUES ("+",".join([m]*len(d))+")",tuple(d.values()))
                for account in ("mail-fixture","wrong"):
                    ins("channel_accounts",dict(id=account,company_id="fixture",channel="email",address_normalized=account+"@example.invalid"))
                ins("customers",dict(id="purpose",name="Fixture",status="待开发",owner_user_id="usr_recovery_fixture"))
                ins("contacts",dict(id="purpose-old",customer_id="purpose",email="investors@purpose.example.invalid",role="Investor Relations"))
                ins("tasks",dict(id="purpose-task",customer_id="purpose",status="open",task_type="first_touch",is_send=0))
                for eid,status,approval,remote,meta in (
                    ("purpose-parent","cancelled","revoked","REMOTE-FIXTURE",{}),
                    ("EML-purpose-clone","awaiting_approval","awaiting_approval",None,{"restored_personal_cancelled_schedule":True,"supersedes_email_id":"purpose-parent"})):
                    row=dict(id=eid,customer_id="purpose",contact_id="purpose-old",task_id="purpose-task",to_addr="investors@purpose.example.invalid",cc="",subject="Fixture",body_text="Fixture",body_html="Fixture",attachments_json="[]",status=status,approval_status=approval,email_mcp_msgid=remote,mailbox_account_id="mail-fixture",sales_owner_user_id="usr_recovery_fixture",ai_metadata_json=json.dumps(meta),created_at=STAMP,updated_at=STAMP,review_held_at=STAMP if eid=="EML-purpose-clone" else None)
                    row["content_hash"]=compute_content_hash(row)
                    ins("email_outbox",row)
                ins("personal_email_handoff_intents",dict(email_id="purpose-parent",sales_owner_user_id="usr_recovery_fixture",mailbox_account_id="mail-fixture",approved_content_hash="fixture",send_at_beijing=STAMP,state="cancelled",remote_msgid="REMOTE-FIXTURE",created_at=STAMP,changed_at=STAMP))
                ins("crm_intake_trial_jobs",dict(customer_id="purpose",stage="awaiting_approval",next_attempt_at=STAMP,contact_id="purpose-old",outbox_id="EML-purpose-clone",updated_at=STAMP))
                ins("crm_qev_verifications",dict(email="investors@purpose.example.invalid",status="passed",verdict="valid",checked_at=STAMP,updated_at=STAMP))
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                purpose_seed(admin,"%s")
            purpose_seed(local,"?");local.commit()
            job=dict(verification_reason=P.REASON,customer_id="purpose",failed_contact_id="purpose-old",failed_email="investors@purpose.example.invalid")
            def compare(expected):
                with pool.transaction(read_only=True) as c:
                    with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")):
                        pg=P.current(c,job,repository=PurposeEvidence(c))
                    sq=P.current(local,job)
                    assert bool(pg)==bool(sq)==expected,(pg,sq)
                    if expected:assert pg["id"]==sq["id"]=="EML-purpose-clone" and pg["content_hash"]==sq["content_hash"]
            compare(True);checks+=1
            # Each mutation is independently rolled back; same original policy
            # for owner, receipt, content, current task and cross-channel state.
            for sql in (
                "UPDATE personal_email_handoff_intents SET state='delivery_unknown' WHERE email_id='purpose-parent'",
                "UPDATE personal_email_handoff_intents SET remote_msgid='wrong' WHERE email_id='purpose-parent'",
                "UPDATE personal_email_handoff_intents SET mailbox_account_id='wrong' WHERE email_id='purpose-parent'",
                "UPDATE email_outbox SET body_text='tampered' WHERE id='EML-purpose-clone'",
                "UPDATE email_outbox SET review_held_at=NULL WHERE id='EML-purpose-clone'",
                "UPDATE email_outbox SET sent_at='2026-11-29' WHERE id='purpose-parent'",
                "UPDATE email_outbox SET approved_at='2026-11-29' WHERE id='EML-purpose-clone'",
                "UPDATE email_outbox SET mailbox_account_id='wrong' WHERE id='purpose-parent'",
                "UPDATE customers SET status='已回复' WHERE id='purpose'",
                "UPDATE customers SET owner_user_id=NULL WHERE id='purpose'",
                "UPDATE tasks SET claimed_by='fixture' WHERE id='purpose-task'",
                "UPDATE tasks SET is_send=1 WHERE id='purpose-task'",
                "UPDATE crm_intake_trial_jobs SET outbox_id='purpose-parent' WHERE customer_id='purpose'",
                "UPDATE contacts SET email='other@purpose.example.invalid' WHERE id='purpose-old'",
                "INSERT INTO tasks(id,customer_id,status,is_send) VALUES('purpose-other','purpose','open',1)",
                "INSERT INTO whatsapp_outbox(id,customer_id,status,recipient_name,phone_e164,message,send_at_beijing,content_hash) VALUES('purpose-wa','purpose','draft','Fixture','+10000000000','Fixture','2026-11-29','fixture')",
                "INSERT INTO email_outbox(id,customer_id,status) VALUES('purpose-other-email','purpose','draft')",
                "INSERT INTO events(id,customer_id,direction,event_type,channel) VALUES('purpose-in','purpose','in','客户回复','email')",
                "INSERT INTO events(id,customer_id,direction,event_type,channel) VALUES('purpose-out','purpose','out','fixture','email')",
            ):
                # Admin transaction is committed for the independent role;
                # explicit inverse restoration is fixture-only.
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    admin.execute(sql)
                local.execute(sql);compare(False);checks+=1
                local.rollback()
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    # Restore just the fixture rows using the original local snapshot.
                    for table,key in (("events","id"),("whatsapp_outbox","id"),("email_outbox","id"),("tasks","id"),("personal_email_handoff_intents","email_id"),("crm_intake_trial_jobs","customer_id"),("contacts","id"),("customers","id")):
                        if sql.startswith("INSERT INTO "+table+"("):
                            if table=="events":admin.execute("DELETE FROM activity_attribution WHERE event_id IN ('purpose-in','purpose-out')")
                            admin.execute("DELETE FROM "+table+" WHERE "+key+" LIKE 'purpose-%%' AND "+key+" NOT IN ('purpose-parent','EML-purpose-clone','purpose-task','purpose-old')")
                        elif sql.startswith("UPDATE "+table+" SET"):
                            column=sql.split(" SET ",1)[1].split("=",1)[0]
                            for row in local.execute("SELECT "+key+","+column+" FROM "+table+" WHERE "+key+" LIKE 'purpose%' OR "+key+"='EML-purpose-clone'"):
                                admin.execute("UPDATE "+table+" SET "+column+"=%s WHERE "+key+"=%s",(row[1],row[0]))
                compare(True);checks+=1
            with pool.transaction(read_only=True) as c:
                assert QEVRepository(c,dialect="postgresql").query("verification",job["failed_email"]).fetchone()["verdict"]=="valid";checks+=1
            # Required source proof cannot be omitted or forged by this role.
            with admin.transaction():
                admin.execute("REVOKE SELECT (remote_msgid) ON p3_prospect.personal_email_handoff_intents FROM p3_qev_recovery")
            try:
                with pool.transaction(read_only=True) as c:P.current(c,job,repository=PurposeEvidence(c))
            except errors.InsufficientPrivilege:checks+=1
            else:raise AssertionError("Missing source proof accepted")
            from postgres_worker_preflight import missing_prerequisites
            with pool.transaction(read_only=True) as c:
                assert ("personal_email_handoff_intents","SELECT","remote_msgid") in missing_prerequisites(c,"qev_purpose_source");checks+=1
                assert not missing_prerequisites(c,"qev_recovery");checks+=1
            with admin.transaction():
                admin.execute("GRANT SELECT (remote_msgid) ON p3_prospect.personal_email_handoff_intents TO p3_qev_recovery")
            compare(True);checks+=1
            with pool.transaction(read_only=True) as c:
                assert not missing_prerequisites(c,"qev_purpose_source");checks+=1
            for sql in ("UPDATE personal_email_handoff_intents SET state='cancelled'","UPDATE email_outbox SET review_held_at=NULL","UPDATE tasks SET processing_state='idle'","UPDATE crm_intake_trial_jobs SET outbox_id=NULL"):
                try:
                    with pool.transaction() as c:c.execute(sql)
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Unexpected source write authority "+sql)
            # Separate writer role for technical verification fields only.
            from postgres_recipient_purpose_worker import GRANTS as PURPOSE_GRANTS, PurposeWorkerPort
            from postgres_qev_gate import PurposeRecoveryEvidence
            from postgres_qev_recovery import reconcile_purpose
            import crm_contact_research_service as C
            purpose_role=PurposeRecoveryEvidence.role
            purpose_password=secrets.token_urlsafe(32)
            install_fixture_role(admin,root,purpose_password,role=purpose_role,grants=PURPOSE_GRANTS)
            def seed_candidate(c,m):
                c.execute("UPDATE customers SET domain="+m+" WHERE id='purpose'",("purpose.example.invalid",))
                def ins(t,d):c.execute("INSERT INTO "+t+" ("+",".join(d)+") VALUES ("+",".join([m]*len(d))+")",tuple(d.values()))
                ins("contacts",dict(id="purpose-buyer",customer_id="purpose",name="Fixture Buyer",role="Purchasing Manager",email="buyer@purpose.example.invalid",source=C.SOURCE_PREFIX+":https://purpose.example.invalid/contact",verify_result="待核验",verify_note=C.PENDING_VERIFY_NOTE,notes="页面摘录：buyer@purpose.example.invalid",email_mx=0))
                ins("contacts",dict(id="purpose-info",customer_id="purpose",email="info@purpose.example.invalid",source="fixture",verify_result="通过",email_mx=1,verified_at=STAMP))
                ins("crm_qev_verifications",dict(email="info@purpose.example.invalid",status="passed",verdict="valid",safe_to_send=1,accept_all=0,disposable=0,checked_at=STAMP,updated_at=STAMP,valid_until="2099-01-01"))
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                seed_candidate(admin,"%s")
            seed_candidate(local,"?")
            from postgres_recipient_purpose_seed import GRANTS as SEED_GRANTS, seed_isolated, PurposeSeedPort
            from postgres_qev_gate import PurposeSeedEvidence
            seed_role=PurposeSeedEvidence.role
            seed_password=secrets.token_urlsafe(32)
            install_fixture_role(admin,root,seed_password,role=seed_role,grants=SEED_GRANTS)
            # Existing P3 reservation guard pattern: trigger has a dedicated
            # NOLOGIN definer, never give the seed role reservation writes.
            with admin.transaction():
                admin.execute("CREATE ROLE p3_purpose_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_purpose_guard")
                admin.execute("GRANT SELECT,INSERT,DELETE ON p3_prospect.active_task_reservations TO p3_purpose_guard")
                admin.execute("ALTER FUNCTION p3_prospect.active_task_guard() OWNER TO p3_purpose_guard")
                admin.execute("ALTER FUNCTION p3_prospect.active_task_guard() SECURITY DEFINER")
                admin.execute("ALTER FUNCTION p3_prospect.active_task_guard() SET search_path TO pg_catalog,p3_prospect,pg_temp")
                admin.execute("REVOKE ALL ON FUNCTION p3_prospect.active_task_guard() FROM PUBLIC")
                admin.execute("ALTER TABLE p3_prospect.email_outbox ENABLE ROW LEVEL SECURITY")
                admin.execute("CREATE POLICY purpose_fixture_read ON p3_prospect.email_outbox FOR SELECT TO p3_qev_purpose_seed,p3_qev_purpose,p3_qev_recovery,p3_qev_worker USING(true)")
                eligible="status='awaiting_approval' AND approval_status='awaiting_approval' AND approved_at IS NULL AND approved_content_hash IS NULL AND scheduled_at IS NULL AND sent_at IS NULL AND smtp_message_id IS NULL AND email_mcp_msgid IS NULL"
                admin.execute("CREATE POLICY purpose_fixture_hold ON p3_prospect.email_outbox FOR UPDATE TO p3_qev_purpose_seed USING("+eligible+") WITH CHECK("+eligible+" AND review_held_at IS NOT NULL)")


            with admin.transaction():
                admin.execute("UPDATE p3_prospect.email_outbox SET review_held_at=NULL WHERE id='EML-purpose-clone'")
            local.execute("UPDATE email_outbox SET review_held_at=NULL WHERE id='EML-purpose-clone'")
            with open_runtime(postgres_root=root,postgres_role=seed_role,postgres_password=seed_password,postgres_schema_contract=contract,max_size=1) as seed_pool,patch.object(P,"now_str",return_value=STAMP):
                # Permission failure must leave the source and task unchanged.
                with admin.transaction():
                    admin.execute("REVOKE INSERT (new_value) ON p3_prospect.change_log FROM p3_qev_purpose_seed")
                try:seed_isolated(seed_pool,customer_ids=["purpose"])
                except PermissionError:checks+=1
                else:raise AssertionError("Missing audit privilege not detected")
                with admin.transaction():
                    assert admin.execute("SELECT review_held_at FROM p3_prospect.email_outbox WHERE id='EML-purpose-clone'").fetchone()[0] is None;checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_prospect.crm_contact_recovery_jobs WHERE customer_id='purpose'").fetchone()[0]==0;checks+=1
                    admin.execute("GRANT INSERT (new_value) ON p3_prospect.change_log TO p3_qev_purpose_seed")
                with patch.object(PurposeSeedPort,"update_seed_task",side_effect=RuntimeError("fixture task failure")):
                    try:seed_isolated(seed_pool,customer_ids=["purpose"])
                    except RuntimeError as exc:
                        assert str(exc)=="fixture task failure";checks+=1
                    else:raise AssertionError("Partial seed committed")
                with admin.transaction():
                    assert admin.execute("SELECT review_held_at FROM p3_prospect.email_outbox WHERE id='EML-purpose-clone'").fetchone()[0] is None;checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_prospect.crm_contact_recovery_jobs WHERE customer_id='purpose'").fetchone()[0]==0;checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id='EML-purpose-clone'").fetchone()[0]==0;checks+=1
                with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")):
                    assert seed_isolated(seed_pool,customer_ids=["purpose"])==1;checks+=1
                    assert seed_isolated(seed_pool,customer_ids=["purpose"])==0;checks+=1
                assert P.seed(local,customer_ids=["purpose"])==1;local.commit()
                assert P.seed(local,customer_ids=["purpose"])==0;checks+=1
                with admin.transaction():
                    for table,cols,where in (
                        ("email_outbox","review_held_at,status,approval_status,content_hash","id='EML-purpose-clone'"),
                        ("tasks","processing_state,kind,next_worker_at,note,updated_at","id='purpose-task'"),
                        ("crm_contact_recovery_jobs","customer_id,owner_user_id,failed_contact_id,failed_email,verification_reason,state,last_reason,next_worker_at","customer_id='purpose'"),
                        ("change_log","entity,entity_id,field,old_value,new_value,actor,reason","entity_id IN ('EML-purpose-clone','purpose-task') ORDER BY entity,field")):
                        pg=admin.execute("SELECT "+cols+" FROM p3_prospect."+table+" WHERE "+where).fetchall()
                        sq=local.execute("SELECT "+cols+" FROM "+table+" WHERE "+where).fetchall()
                        assert pg and [tuple(x) for x in pg]==[tuple(x) for x in sq],(table,pg,sq);checks+=1
                with seed_pool.transaction() as c:
                    assert c.execute("UPDATE email_outbox SET review_held_at=%s WHERE id='protected-draft'",(STAMP,)).rowcount==0;checks+=1
                for sql in ("UPDATE email_outbox SET status='cancelled'","UPDATE tasks SET is_send=1","UPDATE contacts SET verify_result='通过'","UPDATE personal_email_handoff_intents SET state='cancelled'","UPDATE crm_contact_recovery_jobs SET state='completed'","UPDATE crm_intake_trial_jobs SET outbox_id=NULL","DELETE FROM active_task_reservations"):
                    try:
                        with seed_pool.transaction() as c:c.execute(sql)
                    except errors.InsufficientPrivilege:checks+=1
                    else:raise AssertionError("Unexpected seed write "+sql)
            with open_runtime(postgres_root=root,postgres_role=purpose_role,postgres_password=purpose_password,postgres_schema_contract=contract,max_size=1) as purpose_pool,patch.object(P,"now_str",return_value=STAMP):
                # Seed timestamp is real SQLite time; use a fixed due instant
                # in both engines without changing the original decision.
                with admin.transaction():
                    admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET next_worker_at=%s WHERE customer_id='purpose'",(STAMP,))
                local.execute("UPDATE crm_contact_recovery_jobs SET next_worker_at=? WHERE customer_id='purpose'",(STAMP,));local.commit()
                def compare_state(state):
                    with purpose_pool.transaction(read_only=True) as c:
                        pg=R.customer_snapshot(c,"purpose",repository=QEVRepository(c,dialect="postgresql"))[0]
                    sq=R.customer_snapshot(local,"purpose")[0]
                    assert pg["state"]==sq["state"]==state,(pg,sq)
                    for key in ("last_reason","selected_contact_id","candidates_checked","research_calls"):
                        assert pg[key]==sq[key],(key,pg,sq)
                with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")),patch.object(Q,"_default_transport",side_effect=AssertionError("Real provider")):
                    outcome=reconcile_purpose(purpose_pool,configured_path=folder)
                assert outcome["processed"]==1 and not outcome["ai_called"] and not outcome["qev_called"];checks+=1
                R.reconcile(local,seed=False,customer_ids=["purpose"]);local.commit()
                compare_state("verifying_email");checks+=1
                with purpose_pool.transaction(read_only=True) as c:
                    assert QEVRepository(c,dialect="postgresql").query("verification","buyer@purpose.example.invalid").fetchone()["status"]=="queued";checks+=1
                    assert c.execute("SELECT verify_result FROM contacts WHERE id='purpose-buyer'").fetchone()[0]=="待核验";checks+=1
                # Actual independent QEV role, injected DNS/paid response.
                with open_runtime(postgres_root=root,postgres_role=WORKER_ROLE,postgres_password=worker_password,postgres_schema_contract=contract,max_size=1) as worker:
                    result=run_isolated(worker,configured_path=folder,limit=1,only_email="buyer@purpose.example.invalid",mx_resolver=lambda _:("ok",1),
                        transport=lambda email,key:{"success":True,"email":email,"result":"valid","safe_to_send":True,"accept_all":False,"disposable":False,"role":False,"reason":"fixture"})
                    assert result["verified"]==1 and result["api_calls"]==1;checks+=1
                # Mirror the exact synthetic provider and DNS evidence into
                # SQLite for the original policy parity comparison.
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    for table,where in (("crm_qev_verifications","email='buyer@purpose.example.invalid'"),("crm_qev_mx_domains","domain='purpose.example.invalid'"),("crm_qev_mx_audit","email='buyer@purpose.example.invalid'")):
                        cursor=admin.execute("SELECT * FROM "+table+" WHERE "+where)
                        names=[d.name for d in cursor.description]
                        rows=cursor.fetchall()
                        local.execute("DELETE FROM "+table+" WHERE "+where)
                        if table=="crm_qev_mx_audit":names.remove("id")
                        for row in rows:
                            local.execute("INSERT INTO "+table+" ("+",".join(names)+") VALUES ("+",".join(["?"]*len(names))+")",tuple(row[k] for k in names))
                local.commit()
                # Negative evidence: stale/mismatched source, explicit operator
                # restriction, no same-address MX audit. No contact writes.
                with purpose_pool.transaction(read_only=True) as c:
                    port=PurposeWorkerPort(c)
                    candidate=dict(c.execute("SELECT id,customer_id,name,role,role_class,email,email_type,is_do_not_send,source,verified_at,email_mx,verify_result,verify_note,notes FROM contacts WHERE id='purpose-buyer'").fetchone())
                    customer=dict(port.customer("purpose"))
                    for changes in ({"is_do_not_send":1},{"source":"fixture"},{"source":C.SOURCE_PREFIX+":https://other.example.invalid/contact"},{"notes":"页面摘录：other@purpose.example.invalid"},{"verify_note":"operator note"},{"email":"other@purpose.example.invalid","notes":"页面摘录：other@purpose.example.invalid"}):
                        bad={**candidate,**changes}
                        assert P.apply_cached_mx(c,bad,customer,repository=port)==bad;checks+=1
                    assert port.cached_mx("purpose.example.invalid","2099-01-02","buyer@purpose.example.invalid") is None;checks+=1
                # A row-local audit failure after technical UPDATE rolls
                # back the entire job savepoint, including MX and audit.
                with patch.object(R,"nowstr",return_value="2026-11-30 10:21:00"),patch.object(PurposeWorkerPort,"audit",side_effect=ValueError("fixture audit failure")):
                    failed=reconcile_purpose(purpose_pool,configured_path=folder)
                    assert failed["items"][0]["state"]=="retry_wait";checks+=1
                with purpose_pool.transaction(read_only=True) as c:
                    assert c.execute("SELECT verify_result FROM contacts WHERE id='purpose-buyer'").fetchone()[0]=="待核验";checks+=1
                    assert c.execute("SELECT count(*) FROM change_log WHERE entity_id='purpose-buyer'").fetchone()[0]==0;checks+=1
                with patch.object(R,"nowstr",return_value="2026-11-30 10:21:00"):
                    reconcile_purpose(purpose_pool,configured_path=folder)
                    R.reconcile(local,seed=False,customer_ids=["purpose"]);local.commit()
                compare_state("existing_email_protected");checks+=1
                with purpose_pool.transaction(read_only=True) as c:
                    assert c.execute("SELECT verify_result,email_mx,verified_at,verify_note FROM contacts WHERE id='purpose-buyer'").fetchone()[:]==tuple(local.execute("SELECT verify_result,email_mx,verified_at,verify_note FROM contacts WHERE id='purpose-buyer'").fetchone());checks+=1
                    pg_audit=c.execute("SELECT field,old_value,new_value,actor,reason FROM change_log WHERE entity='contacts' AND entity_id='purpose-buyer' ORDER BY field").fetchall()
                    sq_audit=local.execute("SELECT field,old_value,new_value,actor,reason FROM change_log WHERE entity='contacts' AND entity_id='purpose-buyer' ORDER BY field").fetchall()
                    assert len(pg_audit)==4 and [tuple(x) for x in pg_audit]==[tuple(x) for x in sq_audit];checks+=1
                    assert c.execute("SELECT status,approval_status FROM email_outbox WHERE id='EML-purpose-clone'").fetchone()[:]==("awaiting_approval","awaiting_approval");checks+=1
                    assert c.execute("SELECT verdict FROM crm_qev_verifications WHERE email='investors@purpose.example.invalid'").fetchone()[0]=="valid";checks+=1
                # Read-only prewrite role: exercise the original owner and
                # signed receipt protocol, not an injected successful dict.
                from postgres_recovery_draft_preflight import GRANTS as DRAFT_READS, inspect_isolated, inspect_admission_isolated, RecoveryDraftPort
                from postgres_qev_gate import RecoveryDraftEvidence
                import multi_sales_step4_transport as STEP4
                import multi_sales_employee_transport_protocol as CONTROL
                import httpx
                draft_role=RecoveryDraftEvidence.role
                draft_password=secrets.token_urlsafe(32)
                from postgres_commercial_context import READS as CONTEXT_READS,context_isolated,exercise_writer_fixture
                context_grants={t:{"SELECT":cols} for t,cols in DRAFT_READS.items()}
                for t,cols in CONTEXT_READS.items():
                    if t not in context_grants:context_grants[t]={"SELECT":cols}
                    elif context_grants[t]["SELECT"] is not None:
                        context_grants[t]["SELECT"]=",".join(dict.fromkeys((context_grants[t]["SELECT"]+","+cols).split(",")))
                install_fixture_role(admin,root,draft_password,role=draft_role,grants=context_grants)
                from postgres_recovery_draft_preflight import PREWRITE_WRITES,prepare_generic_isolated
                from postgres_qev_gate import GenericPrewriteEvidence
                prewrite_role=GenericPrewriteEvidence.role
                prewrite_password=secrets.token_urlsafe(32)
                prewrite_grants={t:{"SELECT":cols} for t,cols in DRAFT_READS.items()}
                prewrite_grants["lanjing_generic_prewrite_reviews"].update(PREWRITE_WRITES)
                install_fixture_role(admin,root,prewrite_password,role=prewrite_role,grants=prewrite_grants)
                with admin.transaction():
                    admin.execute("ALTER POLICY purpose_fixture_read ON p3_prospect.email_outbox TO p3_qev_purpose_seed,p3_qev_purpose,p3_qev_recovery,p3_qev_worker,p3_qev_draft_reader,p3_qev_prewrite")
                from postgres_qev_gate import RecoveryClaimEvidence
                claim_role=RecoveryClaimEvidence.role
                claim_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,claim_password,role=claim_role,grants=CLAIM_GRANTS)
                from postgres_first_touch_dependency import ROLE as DEP_ROLE,GRANTS as DEP_GRANTS,reconcile_isolated as dep_reconcile
                dep_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,dep_password,role=DEP_ROLE,grants=DEP_GRANTS)
                from postgres_intake_dependency import ROLE as INTAKE_ROLE,GRANTS as INTAKE_GRANTS,reconcile_isolated as intake_reconcile
                intake_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,intake_password,role=INTAKE_ROLE,grants=INTAKE_GRANTS)
                from postgres_intake_research_claim import ROLE as IR_ROLE,GRANTS as IR_GRANTS,ClaimPort as IRPort,claim_isolated as ir_claim,settle_failure_isolated as ir_fail
                ir_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,ir_password,role=IR_ROLE,grants=IR_GRANTS)
                from postgres_intake_research_result import ROLE as IR_RESULT_ROLE,GRANTS as IR_RESULT_GRANTS,ResultPort as IRResultPort,PendingMigration,settle_official_isolated,settle_identity_isolated
                ir_result_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,ir_result_password,role=IR_RESULT_ROLE,grants=IR_RESULT_GRANTS)
                from postgres_recovery_draft_swap import GRANTS as SWAP_GRANTS,swap_fixture,record_fixture_generation_failure,inspect_fixture_outcome
                from postgres_provider_audit import ROLE as AUDIT_ROLE,GRANTS as AUDIT_GRANTS,audit_scope
                audit_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,audit_password,role=AUDIT_ROLE,grants=AUDIT_GRANTS)
                from postgres_qev_gate import RecoverySwapEvidence
                swap_role=RecoverySwapEvidence.role
                swap_password=secrets.token_urlsafe(32)
                install_fixture_role(admin,root,swap_password,role=swap_role,grants=SWAP_GRANTS)
                from postgres_p3_permissions import definer
                with admin.transaction():
                    admin.execute("ALTER POLICY purpose_fixture_read ON p3_prospect.email_outbox TO p3_qev_purpose_seed,p3_qev_purpose,p3_qev_recovery,p3_qev_worker,p3_qev_draft_reader,p3_qev_prewrite,p3_qev_draft_claim,p3_qev_draft_swap,p3_first_touch_dependency,p3_intake_dependency,p3_intake_research_claim")
                    admin.execute("GRANT SELECT(id),UPDATE(configured) ON p3_prospect.approval_runtime_config TO p3_purpose_guard")
                    definer(admin,SCHEMA,"lock_approval_runtime","","void","""BEGIN
                        PERFORM 1 FROM approval_runtime_config WHERE id=1 FOR UPDATE;
                        IF NOT FOUND THEN RAISE EXCEPTION 'missing config'; END IF;
                    END""","p3_purpose_guard",(claim_role,swap_role))
                    definer(admin,SCHEMA,"serialize_occupancy","","trigger","""BEGIN
                        PERFORM lock_approval_runtime(); RETURN NULL;
                    END""","p3_purpose_guard",())
                    admin.execute("CREATE POLICY fixture_swap_cancel ON p3_prospect.email_outbox FOR UPDATE TO p3_qev_draft_swap USING("+eligible+") WITH CHECK(status='cancelled' AND approval_status='revoked' AND approved_at IS NULL AND scheduled_at IS NULL AND sent_at IS NULL)")
                    admin.execute("INSERT INTO p3_prospect.customers(id,name,owner_user_id) VALUES('id-counter-fixture','Historical ID fixture','usr_recovery_fixture')")
                    admin.execute("INSERT INTO p3_prospect.tasks(id,customer_id,status) VALUES('TSK-10019','id-counter-fixture','done')")
                    admin.execute("INSERT INTO p3_prospect.email_outbox(id,customer_id,to_addr,status) VALUES('EML-10010','id-counter-fixture','history@example.invalid','cancelled')")
                    admin.execute("CREATE ROLE p3_display_allocator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                    from postgres_display_ids import install,CONTRACT as ID_CONTRACT
                    install(admin,SCHEMA,owner="p3_display_allocator",grantees={swap_role:('email_outbox','tasks'),IR_RESULT_ROLE:('contacts',),INTAKE_ROLE:('contacts',)})
                    contract["display_id_counters"]=ID_CONTRACT
                    # Same private guard ownership as postgres_p3_business_rehearsal.
                    # No access to human approval records by the Intake worker.
                    admin.execute("CREATE ROLE p3_business_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS")
                    admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_business_guard")
                    admin.execute("GRANT SELECT ON p3_prospect.lanjing_human_account_decisions TO p3_business_guard")
                    admin.execute("ALTER FUNCTION p3_prospect.customer_guard() OWNER TO p3_business_guard")
                    admin.execute("ALTER FUNCTION p3_prospect.customer_guard() SECURITY DEFINER")
                    admin.execute("ALTER FUNCTION p3_prospect.customer_guard() SET search_path TO pg_catalog,p3_prospect,pg_temp")
                    admin.execute("REVOKE ALL ON FUNCTION p3_prospect.customer_guard() FROM PUBLIC")
                    admin.execute("ALTER TABLE p3_prospect.contacts ENABLE ROW LEVEL SECURITY")
                    admin.execute("CREATE POLICY ir_other_fixture_contacts ON p3_prospect.contacts TO PUBLIC USING(current_user<>'p3_intake_research_result') WITH CHECK(current_user<>'p3_intake_research_result')")
                    admin.execute("CREATE POLICY ir_result_fixture_read ON p3_prospect.contacts FOR SELECT TO p3_intake_research_result USING(true)")
                    admin.execute("""CREATE POLICY ir_result_fixture_pending ON p3_prospect.contacts FOR INSERT TO p3_intake_research_result WITH CHECK(
                        verify_result='待核验' AND is_do_not_send=0 AND is_primary=0 AND is_fallback=0
                        AND verified_at IS NULL AND email_mx IS NULL AND email_status IS NULL
                        AND source LIKE 'Agent官网研究:https://%' AND EXISTS(SELECT 1 FROM p3_prospect.customers c
                            WHERE c.id=customer_id AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                            AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除')
                              OR (c.excluded=0 AND c.status='待开发' AND EXISTS(SELECT 1 FROM p3_prospect.change_log l
                                  WHERE l.entity='crm_intake_trial_jobs' AND l.entity_id=c.id AND l.field='card_independent_website_recovery')))))""")
                    admin.execute("""CREATE POLICY ir_result_fixture_identity ON p3_prospect.contacts FOR UPDATE TO p3_intake_research_result
                        USING(EXISTS(SELECT 1 FROM p3_prospect.customers c WHERE c.id=customer_id AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                            AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除')
                              OR (c.excluded=0 AND c.status='待开发' AND EXISTS(SELECT 1 FROM p3_prospect.change_log l
                                  WHERE l.entity='crm_intake_trial_jobs' AND l.entity_id=c.id AND l.field='card_independent_website_recovery')))))
                        WITH CHECK(EXISTS(SELECT 1 FROM p3_prospect.customers c WHERE c.id=customer_id AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                            AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除')
                              OR (c.excluded=0 AND c.status='待开发' AND EXISTS(SELECT 1 FROM p3_prospect.change_log l
                                  WHERE l.entity='crm_intake_trial_jobs' AND l.entity_id=c.id AND l.field='card_independent_website_recovery')))))""")
                    admin.execute("CREATE ROLE p3_intake_source_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                    admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_intake_source_guard")
                    admin.execute("GRANT SELECT(id,customer_id,email,source,verify_result,is_do_not_send,verify_note,notes),UPDATE(source,verify_note,notes,verified_at,email_mx) ON p3_prospect.contacts TO p3_intake_source_guard")
                    admin.execute("GRANT SELECT(id,excluded,status,source_primary,exclude_reason,merged_into) ON p3_prospect.customers TO p3_intake_source_guard")
                    admin.execute("GRANT SELECT(entity,entity_id,field,actor) ON p3_prospect.change_log TO p3_intake_source_guard")
                    definer(admin,SCHEMA,"restore_intake_contact_source","ct text,cid text,addr text,prior text,new_source text,note text,append_note text","integer","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_intake_research_result' OR current_setting('transaction_read_only') <> 'off'
                            OR current_setting('transaction_isolation') <> 'read committed'
                            OR prior NOT LIKE 'External Agent API:%' OR new_source NOT LIKE 'Agent官网研究:https://%'
                            OR note <> 'Agent官网研究候选；自动核验通过前禁止外发' THEN
                            RAISE EXCEPTION 'invalid source recovery' USING ERRCODE='42501';
                        END IF;
                        UPDATE contacts t SET source=new_source,verify_note=note,notes=COALESCE(t.notes,'')||append_note,verified_at=NULL,email_mx=NULL
                        WHERE t.id=ct AND t.customer_id=cid AND lower(t.email)=addr AND t.source=prior
                        AND t.verify_result='待核验' AND t.is_do_not_send IN (0,1)
                        AND t.verify_note='external_agent_unverified_needs_research'
                        AND EXISTS(SELECT 1 FROM customers c WHERE c.id=cid
                        AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                        AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除')
                          OR (c.excluded=0 AND c.status='待开发' AND EXISTS(SELECT 1 FROM change_log l
                              WHERE l.entity='crm_intake_trial_jobs' AND l.entity_id=c.id AND l.field='card_independent_website_recovery'))))
                        AND NOT EXISTS(SELECT 1 FROM change_log l WHERE l.entity='contacts' AND l.entity_id=ct
                        AND l.field IN ('is_do_not_send','verify_result','email') AND l.actor NOT IN ('system','agent','lanjing_research_verifier','lanjing_contact_dnd_reclass_v1'));
                        GET DIAGNOSTICS changed=ROW_COUNT; RETURN changed;
                        END""","p3_intake_source_guard",(IR_RESULT_ROLE,))
                    # Original historical contact UPDATE through the existing
                    # private function/column grant pattern; no direct worker UPDATE.
                    admin.execute("CREATE ROLE p3_intake_history_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                    admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_intake_history_guard")
                    admin.execute("GRANT SELECT(id,customer_id,email,source,verify_note,verify_result,is_do_not_send),UPDATE(email_mx,verified_at,verify_result,is_do_not_send,verify_note,notes) ON p3_prospect.contacts TO p3_intake_history_guard")
                    admin.execute("GRANT SELECT(id,excluded,status,source_primary,merged_into) ON p3_prospect.customers TO p3_intake_history_guard")
                    admin.execute("GRANT SELECT(entity,entity_id,field,actor) ON p3_prospect.change_log TO p3_intake_history_guard")
                    definer(admin,SCHEMA,"verify_intake_historical_contact","ct text,cid text,addr text,prior text,new_notes text,stamp text","integer","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_intake_research_result' OR current_setting('transaction_read_only') <> 'off'
                           OR prior NOT LIKE 'LUOKE_SAVED_CONTACT:%' THEN RAISE EXCEPTION 'invalid historical recovery' USING ERRCODE='42501'; END IF;
                        UPDATE contacts t SET email_mx=1,verified_at=stamp,verify_result='通过',is_do_not_send=0,
                          verify_note='官网同邮箱复核+MX通过；仍需人工审批发送',notes=new_notes
                        WHERE t.id=ct AND t.customer_id=cid AND t.email=addr AND t.source=prior
                          AND t.verify_note='洛可历史联系人档案；澜晶需重新核实目前任职、邮箱与联系资格'
                          AND t.is_do_not_send IN (0,1) AND t.verify_result='待核验'
                          AND EXISTS(SELECT 1 FROM customers c WHERE c.id=cid AND c.source_primary='Customer Intake'
                              AND c.excluded=0 AND c.status='待开发' AND COALESCE(c.merged_into,'')=''
                              AND EXISTS(SELECT 1 FROM change_log l WHERE l.entity='crm_intake_trial_jobs'
                                  AND l.entity_id=cid AND l.field='card_independent_website_recovery'))
                          AND NOT EXISTS(SELECT 1 FROM change_log l WHERE l.entity='contacts' AND l.entity_id=ct
                              AND l.field IN ('is_do_not_send','verify_result','email')
                              AND l.actor NOT IN ('lanjing_legacy_card_sync','lanjing_contact_dnd_reclass_v1','system','agent'));
                        GET DIAGNOSTICS changed=ROW_COUNT; RETURN changed; END""","p3_intake_history_guard",(IR_RESULT_ROLE,))
                    # Reuse existing private contact guard; preserve original MX
                    # SQL predicates, no direct contact write for the Intake role.
                    admin.execute("GRANT SELECT(reason,old_value,new_value) ON p3_prospect.change_log TO p3_intake_history_guard")
                    definer(admin,SCHEMA,"verify_intake_trial_mx","ct text,cid text,pending text,note text,stamp text,original integer,imports text[],repair text,clear_rule text[]","integer","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_intake_dependency' OR current_setting('transaction_read_only') <> 'off'
                           THEN RAISE EXCEPTION 'invalid trial verification role' USING ERRCODE='42501'; END IF;
                        UPDATE contacts SET verify_result='通过',email_mx=1,verified_at=stamp,is_do_not_send=0,verify_note=note
                        WHERE id=ct AND customer_id=cid AND verify_result='待核验'
                          AND is_do_not_send IN (0,1) AND verify_note=pending
                          AND EXISTS(SELECT 1 FROM customers c WHERE c.id=cid AND c.source_primary='Customer Intake'
                              AND COALESCE(c.merged_into,'')=''
                              AND ((c.excluded=1 AND c.status='待背调') OR (c.excluded=0 AND c.status='待开发')))
                          AND NOT EXISTS(SELECT 1 FROM change_log
                            WHERE entity='contacts' AND entity_id=ct
                            AND field IN ('is_do_not_send','verify_result','email')
                            AND actor NOT IN ('lanjing_research_verifier','lanjing_parallel_person_verifier',
                              'lanjing_legacy_card_sync','lanjing_contact_dnd_reclass_v1','system','agent',
                              'lanjing_legacy_referral_worker','lanjing_intake_trial_worker')
                            AND NOT (original=1 AND actor='web' AND reason=ANY(imports))
                            AND NOT (actor='web' AND field='is_do_not_send' AND reason=ANY(imports)
                              AND EXISTS(SELECT 1 FROM change_log fix WHERE fix.entity='contacts'
                                AND fix.entity_id=change_log.entity_id AND fix.field='is_do_not_send'
                                AND fix.actor='lanjing_intake_trial_worker' AND fix.reason=repair
                                AND fix.old_value='1' AND fix.new_value='0') AND contacts.is_do_not_send=0)
                            AND NOT (original=1 AND actor=clear_rule[1] AND field='is_do_not_send'
                                AND new_value='0' AND reason=clear_rule[2]));
                        GET DIAGNOSTICS changed=ROW_COUNT; RETURN changed; END""","p3_intake_history_guard",(INTAKE_ROLE,))
                    definer(admin,SCHEMA,"invalidate_intake_trial_mx","cid text,ct text,outcome text","integer","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_intake_dependency' OR current_setting('transaction_read_only') <> 'off'
                           OR outcome NOT IN ('无MX','语法非法') THEN RAISE EXCEPTION 'invalid trial verification role or result' USING ERRCODE='42501'; END IF;
                        UPDATE contacts SET verify_result=outcome,email_mx=0
                        WHERE id=ct AND customer_id=cid AND verify_result='待核验' AND is_do_not_send IN (0,1)
                          AND EXISTS(SELECT 1 FROM customers c WHERE c.id=cid AND c.source_primary='Customer Intake'
                            AND COALESCE(c.merged_into,'')='' AND ((c.excluded=1 AND c.status='待背调') OR (c.excluded=0 AND c.status='待开发')));
                        GET DIAGNOSTICS changed=ROW_COUNT; RETURN changed; END""","p3_intake_history_guard",(INTAKE_ROLE,))
                    # Existing source guard, with only the original intake contact columns.
                    admin.execute("GRANT INSERT(id,customer_id,name,role,email,source,verify_result,verify_note,is_do_not_send,notes),UPDATE(verify_result) ON p3_prospect.contacts TO p3_intake_source_guard")
                    definer(admin,SCHEMA,"insert_intake_original_contact","ct text,cid text,person text,job_role text,addr text,src text,note text","void","""BEGIN
                        IF session_user::text <> 'p3_intake_dependency' OR src NOT LIKE 'Customer Intake original material:%'
                          OR NOT EXISTS(SELECT 1 FROM customers c WHERE c.id=cid AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                              AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除')
                                OR (c.excluded=0 AND c.status='待开发' AND COALESCE(c.exclude_reason,'')='')))
                          THEN RAISE EXCEPTION 'invalid original contact scope' USING ERRCODE='42501'; END IF;
                        INSERT INTO contacts(id,customer_id,name,role,email,source,verify_result,verify_note,is_do_not_send,notes)
                        VALUES(ct,cid,person,job_role,addr,src,'待核验',note,0,'Exact original supplied material; identity and role unverified.');
                        END""","p3_intake_source_guard",(INTAKE_ROLE,))
                    definer(admin,SCHEMA,"update_intake_original_contact","ct text,cid text,prior text,src text,note text,verified boolean","integer","""DECLARE changed integer; BEGIN
                        IF session_user::text <> 'p3_intake_dependency'
                          OR NOT (src LIKE 'Customer Intake original material:%' OR src LIKE 'Customer Intake business card:%')
                          OR NOT EXISTS(SELECT 1 FROM customers c WHERE c.id=cid AND c.source_primary='Customer Intake' AND COALESCE(c.merged_into,'')=''
                              AND ((c.excluded=1 AND c.status='待背调' AND c.exclude_reason='新接入客户待核验，禁止自动发信；人工确认准入后方可解除')
                                OR (c.excluded=0 AND c.status='待开发' AND COALESCE(c.exclude_reason,'')='')))
                          THEN RAISE EXCEPTION 'invalid original contact scope' USING ERRCODE='42501'; END IF;
                        IF verified THEN
                            UPDATE contacts SET source=src WHERE id=ct AND customer_id=cid AND is_do_not_send=0 AND COALESCE(source,'')=prior;
                        ELSE
                            UPDATE contacts SET source=src,verify_result='待核验',verify_note=note WHERE id=ct AND customer_id=cid AND is_do_not_send=0
                              AND COALESCE(source,'')=prior AND COALESCE(verify_result,'') IN ('','待核验','通过');
                        END IF;
                        GET DIAGNOSTICS changed=ROW_COUNT; RETURN changed; END""","p3_intake_source_guard",(INTAKE_ROLE,))
                    admin.execute("CREATE ROLE p3_writer_fence NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                    from postgres_writer_consistency import install as install_fence
                    install_fence(admin,SCHEMA,owner="p3_writer_fence",grantee=swap_role,claim_grantee=claim_role,dependency_grantee=DEP_ROLE,intake_grantee=INTAKE_ROLE,intake_research_grantee=IR_ROLE,intake_result_grantee=IR_RESULT_ROLE)
                    admin.execute("CREATE ROLE p3_ordinary_claim_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS")
                    admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_ordinary_claim_guard")
                    admin.execute("GRANT SELECT(id,customer_id,status,is_send,processing_state,updated_at,note,opportunity_id,lease_until,next_worker_at),UPDATE(processing_state,updated_at) ON p3_prospect.tasks TO p3_ordinary_claim_guard")
                    admin.execute("GRANT SELECT(id,owner_user_id,excluded,merged_into) ON p3_prospect.customers TO p3_ordinary_claim_guard")
                    admin.execute("GRANT SELECT(id,customer_id,is_do_not_send) ON p3_prospect.contacts TO p3_ordinary_claim_guard")
                    admin.execute("GRANT SELECT(customer_id) ON p3_prospect.recovery_draft_claims TO p3_ordinary_claim_guard")
                    admin.execute("GRANT SELECT(customer_id),INSERT ON p3_prospect.ordinary_first_touch_claims TO p3_ordinary_claim_guard")
                    admin.execute("GRANT EXECUTE ON FUNCTION p3_prospect.lock_approval_runtime() TO p3_ordinary_claim_guard")
                    definer(admin,SCHEMA,"claim_ordinary_first_touch","cid text,tid text,token text,stamp text,proof jsonb","integer", """DECLARE changed integer;
                    BEGIN
                        IF session_user::text <> 'p3_qev_draft_claim' OR current_setting('transaction_read_only') <> 'off'
                           OR current_setting('transaction_isolation') <> 'read committed'
                           OR token !~ '^[0-9a-f]{64}$' OR proof->>'task_id' IS DISTINCT FROM tid
                           OR proof->>'customer_id' IS DISTINCT FROM cid
                           OR proof->>'context_hash' IS NULL OR proof->>'source_revision' IS NULL
                        THEN RAISE EXCEPTION 'ordinary claim identity denied' USING ERRCODE='42501'; END IF;
                        PERFORM lock_approval_runtime();
                        IF EXISTS(SELECT 1 FROM recovery_draft_claims WHERE customer_id=cid)
                           OR EXISTS(SELECT 1 FROM ordinary_first_touch_claims WHERE customer_id=cid)
                        THEN RETURN 0; END IF;
                        UPDATE tasks SET processing_state='prospect_draft_running',updated_at=stamp
                         WHERE id=tid AND customer_id=cid AND status='open' AND is_send=1
                           AND opportunity_id IS NULL AND note IS NOT DISTINCT FROM proof->>'task_note'
                           AND updated_at IS NOT DISTINCT FROM proof->>'task_updated_at'
                           AND COALESCE(processing_state,'') NOT IN ('prospect_quota_wait','needs_human','loop_frozen','prospect_draft_running','awaiting_approval','awaiting_email_approval','awaiting_whatsapp_approval','provider_paused')
                           AND (lease_until IS NULL OR lease_until<=stamp)
                           AND NOT (COALESCE(processing_state,'')='deferred' AND COALESCE(next_worker_at,'')>stamp)
                           AND EXISTS(SELECT 1 FROM customers WHERE id=cid AND owner_user_id=proof->>'owner_user_id' AND excluded=0 AND merged_into IS NULL)
                           AND EXISTS(SELECT 1 FROM contacts WHERE id=proof->>'contact_id' AND customer_id=cid AND is_do_not_send=0);
                        GET DIAGNOSTICS changed=ROW_COUNT;
                        IF changed<>1 THEN RETURN 0; END IF;
                        INSERT INTO ordinary_first_touch_claims(task_id,customer_id,owner_user_id,contact_id,claim_token,claimed_at,snapshot)
                        VALUES(tid,cid,proof->>'owner_user_id',proof->>'contact_id',token,stamp,proof);
                        RETURN 1;
                    END""","p3_ordinary_claim_guard",(claim_role,))
                    admin.execute("CREATE POLICY fixture_swap_insert ON p3_prospect.email_outbox FOR INSERT TO p3_qev_draft_swap WITH CHECK((id LIKE 'EML-fixture-swap-%' OR id ~ '^EML-[0-9]+$') AND ai_provider='fixture' AND "+eligible+")")
                    # Only explicitly synthetic ordinary trial rows in this private cluster.
                    admin.execute("GRANT SELECT(requires_approval) ON p3_prospect.tasks TO p3_qev_draft_swap")
                    # The existing writer cannot directly overwrite body/identity fields.
                    trial_scope="customer_id LIKE 'trial-draft-fixture-%' AND ai_provider IN ('codex','http') AND ai_metadata_json::jsonb->>'synthetic_fixture'='true' AND "+eligible
                    admin.execute("CREATE POLICY fixture_trial_insert ON p3_prospect.email_outbox FOR INSERT TO p3_qev_draft_swap WITH CHECK("+trial_scope+")")
                    admin.execute("GRANT SELECT(id,customer_id,ai_provider,ai_metadata_json,status,approval_status,approved_at,approved_content_hash,scheduled_at,sent_at,smtp_message_id,email_mcp_msgid),UPDATE(body_text,body_html,sales_owner_user_id,mailbox_account_id,sender_identity_hash,signature_snapshot_hash,content_hash) ON p3_prospect.email_outbox TO p3_purpose_guard")
                    admin.execute("CREATE POLICY fixture_trial_freeze ON p3_prospect.email_outbox TO p3_purpose_guard USING("+trial_scope+") WITH CHECK("+trial_scope+")")
                    definer(admin,SCHEMA,"freeze_trial_fixture","eid text,mode text,a text,b text,c text,d text,e text","void","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_qev_draft_swap' THEN RAISE EXCEPTION 'invalid trial freeze role' USING ERRCODE='42501'; END IF;
                        IF mode='copy' THEN
                            UPDATE email_outbox SET body_text=a,body_html=b WHERE id=eid AND customer_id LIKE 'trial-draft-fixture-%' AND ai_metadata_json::jsonb->>'synthetic_fixture'='true';
                        ELSIF mode='owner' THEN
                            UPDATE email_outbox SET sales_owner_user_id=a WHERE id=eid AND customer_id LIKE 'trial-draft-fixture-%' AND ai_metadata_json::jsonb->>'synthetic_fixture'='true';
                        ELSIF mode='identity' THEN
                            UPDATE email_outbox SET sales_owner_user_id=a,mailbox_account_id=b,sender_identity_hash=c,signature_snapshot_hash=d,content_hash=e WHERE id=eid AND customer_id LIKE 'trial-draft-fixture-%' AND ai_metadata_json::jsonb->>'synthetic_fixture'='true';
                        ELSE RAISE EXCEPTION 'invalid freeze mode'; END IF;
                        GET DIAGNOSTICS changed=ROW_COUNT;
                        IF changed<>1 THEN RAISE EXCEPTION 'trial draft changed'; END IF;
                        END""","p3_purpose_guard",(swap_role,))
                    admin.execute("GRANT SELECT(norm_name) ON p3_prospect.customers TO p3_qev_draft_swap")
                    admin.execute("GRANT SELECT(id,excluded,status,exclude_reason),UPDATE(status,excluded,exclude_reason,updated_at) ON p3_prospect.customers TO p3_purpose_guard")
                    admin.execute("GRANT SELECT(customer_id,contact_id,outbox_id),UPDATE(stage,last_error,contact_id,outbox_id,next_attempt_at,updated_at) ON p3_prospect.crm_intake_trial_jobs TO p3_purpose_guard")
                    definer(admin,SCHEMA,"release_trial_fixture","cid text,stamp text,hold text","integer","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_qev_draft_swap' OR cid NOT LIKE 'trial-draft-fixture-%'
                            OR hold <> '新接入客户待核验，禁止自动发信；人工确认准入后方可解除'
                            THEN RAISE EXCEPTION 'invalid trial scope' USING ERRCODE='42501'; END IF;
                        UPDATE customers SET status='待开发',excluded=0,exclude_reason=NULL,updated_at=stamp
                            WHERE id=cid AND status='待背调' AND excluded=1 AND exclude_reason=hold;
                        GET DIAGNOSTICS changed=ROW_COUNT; RETURN changed;
                        END""","p3_purpose_guard",(swap_role,))
                    definer(admin,SCHEMA,"finish_trial_fixture","cid text,new_stage text,new_error text,ct text,eid text,due text,stamp text","integer","""DECLARE changed integer;
                        BEGIN
                        IF session_user::text <> 'p3_qev_draft_swap' OR cid NOT LIKE 'trial-draft-fixture-%'
                            OR new_stage <> 'awaiting_approval' OR new_error <> ''
                            OR NOT EXISTS(SELECT 1 FROM email_outbox WHERE id=eid AND customer_id=cid
                              AND status='awaiting_approval' AND approval_status='awaiting_approval' AND ai_metadata_json::jsonb->>'synthetic_fixture'='true')
                            THEN RAISE EXCEPTION 'invalid trial completion' USING ERRCODE='42501'; END IF;
                        UPDATE crm_intake_trial_jobs SET stage=new_stage,last_error=new_error,
                            contact_id=COALESCE(ct,contact_id),outbox_id=COALESCE(eid,outbox_id),next_attempt_at=due,updated_at=stamp WHERE customer_id=cid;
                        GET DIAGNOSTICS changed=ROW_COUNT; IF changed<>1 THEN RAISE EXCEPTION 'trial job changed'; END IF; RETURN changed;
                        END""","p3_purpose_guard",(swap_role,))
                    for table in ("email_outbox","whatsapp_outbox","customers","crm_users"):
                        admin.execute("CREATE TRIGGER budget_lock BEFORE INSERT OR UPDATE OR DELETE ON p3_prospect."+table+" FOR EACH STATEMENT EXECUTE FUNCTION p3_prospect.serialize_occupancy()")
                def bind_fixture(c,m):
                    c.execute("UPDATE crm_users SET username="+m+" WHERE id='usr_recovery_fixture'",("fixture-recovery@lanjingchemical.com",))
                    c.execute("UPDATE channel_accounts SET company_id='LANJING',address_normalized="+m+" WHERE id='mail-fixture'",("fixture-recovery@lanjingchemical.com",))
                    c.execute("INSERT INTO user_channel_bindings(user_id,account_id,permission,active) VALUES('usr_recovery_fixture','mail-fixture','owner',1)")
                    c.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status) VALUES('mail-fixture',"+m+",'ready')",(STEP4.ENDPOINT,))
                    c.execute("UPDATE channel_accounts SET verification_status='verified',enabled=1 WHERE id='mail-fixture'")
                    c.execute("INSERT INTO crm_user_preferences(user_id,default_email_account_id) VALUES('usr_recovery_fixture','mail-fixture') ON CONFLICT(user_id) DO UPDATE SET default_email_account_id=excluded.default_email_account_id")
                    c.execute("INSERT INTO email_account_signatures(account_id,signature_text,signature_html) VALUES('mail-fixture','Fixture signature','<p>Fixture signature</p>')")
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    bind_fixture(admin,"%s")
                    jid=admin.execute("SELECT id FROM crm_contact_recovery_jobs WHERE customer_id='purpose'").fetchone()[0]
                bind_fixture(local,"?");local.commit()
                key=secrets.token_bytes(32)
                identity=CONTROL.Identity("usr_recovery_fixture","mail-fixture","fixture-recovery@lanjingchemical.com",STEP4.ENDPOINT)
                calls=[]
                response=[404,{"status":"not_found"}]
                def handler(req):
                    assert req.method=="GET" and str(req.url)==STEP4.ENDPOINT+CONTROL.target(identity,"receipt","EML-purpose-clone")
                    verified=CONTROL.verify(identity,req.method,req.url.path,req.headers,req.content,key)
                    assert verified["actor"]==identity.owner_user_id and verified["operation"]=="receipt"
                    calls.append(verified["email_id"])
                    return httpx.Response(response[0],json=response[1])
                transport=httpx.MockTransport(handler)
                with open_runtime(postgres_root=root,postgres_role=draft_role,postgres_password=draft_password,postgres_schema_contract=contract,max_size=1) as draft_pool,patch.dict(os.environ,{STEP4.ENABLED:"1"}):
                    def inspect():return inspect_isolated(draft_pool,jid,transport=transport,key=key)
                    try:inspect_isolated(draft_pool,jid,transport=None,key=key)
                    except PermissionError:checks+=1
                    else:raise AssertionError("Real transport accepted")
                    try:inspect_isolated(draft_pool,jid,transport=transport,key=secrets.token_bytes(32))
                    except RuntimeError as exc:
                        assert str(exc)=="recovery_signed_4193_receipt_unavailable";checks+=1
                    else:raise AssertionError("Invalid request MAC accepted")
                    assert not calls
                    result=inspect()
                    assert result["local_checks_passed"] and result["signed_mock_not_found"] and result["old_email_id"]=="EML-purpose-clone" and not result["ai_authorized"] and not result["created"];checks+=1
                    sqjob=dict(local.execute("SELECT * FROM crm_contact_recovery_jobs WHERE customer_id='purpose'").fetchone())
                    assert R._revalidated_writing_contact(local,sqjob)["id"]==result["selected_contact_id"];checks+=1
                    sqold=R._old_draft_for_atomic_replacement(local,sqjob,receipt_fn=lambda c,u,e:STEP4.receipt(c,u,e,transport=transport,key=key))
                    assert sqold["content_hash"]==result["old_content_hash"] and sqold["updated_at"]==result["old_updated_at"] and len(calls)==2;checks+=1
                    def denied(reason=None):
                        try:inspect()
                        except Exception as exc:
                            if reason:assert reason in str(exc),(reason,type(exc),str(exc))
                        else:raise AssertionError("Unexpected prewrite pass")
                    for code,data in ((503,{}),(404,{"status":"unknown"}),(200,{"ok":True,"external_id":"wrong"}),(200,{"ok":True,"external_id":"EML-purpose-clone","request_hash":"wrong"})):
                        response[:]=[code,data];denied("recovery_signed_4193_receipt_unavailable");checks+=1
                    for state in ("scheduled","sending","sent","delivery_unknown","cancelled"):
                        response[:]=[200,{"ok":True,"external_id":"EML-purpose-clone","request_hash":None,"send_at_beijing":None,"status":state}]
                        denied("recovery_remote_queue_not_confirmed_absent");checks+=1
                    response[:]=[404,{"status":"not_found"}]
                    # No-old-draft invalid recovery does not query 4193.
                    # Approved original and mailbox-full jobs never authorize.
                    with admin.transaction():
                        ids={r["customer_id"]:r["id"] for r in admin.execute("SELECT customer_id,id FROM p3_prospect.crm_contact_recovery_jobs WHERE customer_id IN ('protected','full-ready') OR (customer_id='ready' AND selected_contact_id='ready-alt')")}
                    n=len(calls)
                    empty=inspect_isolated(draft_pool,ids["ready"],transport=transport,key=key)
                    assert empty["old_email_id"] is None and not empty["signed_mock_not_found"] and not empty["ai_authorized"] and len(calls)==n;checks+=1
                    for label in ("protected","full-ready"):
                        try:inspect_isolated(draft_pool,ids[label],transport=transport,key=key)
                        except RuntimeError:assert len(calls)==n;checks+=1
                        else:raise AssertionError("Protected job passed "+label)
                    for sql,undo in (
                        ("UPDATE contacts SET is_do_not_send=1 WHERE id='purpose-buyer'","UPDATE contacts SET is_do_not_send=0 WHERE id='purpose-buyer'"),
                        ("UPDATE crm_qev_verifications SET verdict='invalid' WHERE email='buyer@purpose.example.invalid'","UPDATE crm_qev_verifications SET verdict='valid' WHERE email='buyer@purpose.example.invalid'"),
                        ("UPDATE email_outbox SET body_text='tampered' WHERE id='EML-purpose-clone'","UPDATE email_outbox SET body_text='Fixture' WHERE id='EML-purpose-clone'"),
                        ("UPDATE user_channel_bindings SET active=0 WHERE account_id='mail-fixture'","UPDATE user_channel_bindings SET active=1 WHERE account_id='mail-fixture'"),
                        ("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4201' WHERE mailbox_account_id='mail-fixture'","UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193' WHERE mailbox_account_id='mail-fixture'"),
                        ("UPDATE crm_contact_recovery_jobs SET draft_attempts=1,last_draft_date='2026-11-30' WHERE customer_id='purpose'","UPDATE crm_contact_recovery_jobs SET draft_attempts=0,last_draft_date=NULL WHERE customer_id='purpose'")):
                        with admin.transaction():
                            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp");admin.execute(sql)
                        n=len(calls);denied();assert len(calls)==n,sql;checks+=1
                        with admin.transaction():
                            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp");admin.execute(undo)
                    with admin.transaction():
                        admin.execute("REVOKE SELECT (body_text) ON p3_prospect.email_outbox FROM p3_qev_draft_reader")
                    n=len(calls);denied("Missing recovery draft read privileges");assert len(calls)==n;checks+=1
                    with admin.transaction():
                        admin.execute("GRANT SELECT (body_text) ON p3_prospect.email_outbox TO p3_qev_draft_reader")
                    assert inspect()["signed_mock_not_found"];checks+=1
                    import multi_sales_email_policy as SENDER
                    import approval_budget_service as BUDGET
                    import lanjing_generic_recipient_review as GENERIC
                    import prospect_procurement_first_v3 as PROC
                    import prospect_post_promotion_v3 as POST
                    with patch.dict(os.environ,{"CRM_NATIVE_EMPLOYEE_ROUTING":"1","CRM_ACTIVE_COMPANY":"LANJING",PROC.FLAG:"1"}),patch.object(LIMITS,"read",return_value=config):
                        def admit(j=jid):return inspect_admission_isolated(draft_pool,j,transport=transport,key=key)
                        def reject(reason,j=jid):
                            try:admit(j)
                            except (RuntimeError,NotImplementedError) as exc:assert reason in str(exc),(reason,str(exc))
                            else:raise AssertionError("Unexpected admission "+reason)
                        admission=admit()
                        assert admission["admission_snapshot_passed"] and not admission["ai_authorized"] and not admission["created"];checks+=1
                        sender=SENDER.ai_sender_context(local,"purpose")
                        assert admission["sender_binding"]=={k:sender[k] for k in ("user_id","mailbox_account_id","signature_hash")};checks+=1
                        assert admission["approval_remaining"]==BUDGET.check(local,"email",customer_id="purpose")["remaining"]["email"];checks+=1
                        with draft_pool.transaction(read_only=True) as c:
                            port=RecoveryDraftPort(c)
                            for address in ("buyer@purpose.example.invalid","sales@purpose.example.invalid","info@purpose.example.invalid"):
                                assert GENERIC.evaluate(c,"purpose",address,repository=port)==GENERIC.evaluate(local,"purpose",address);checks+=1
                            from approval_repository import PostgresApprovalRepository
                            try:PostgresApprovalRepository(c).lock()
                            except PermissionError:checks+=1
                            else:raise AssertionError("Read-only capacity reservation accepted")
                        for sql,undo,reason in (
                            ("UPDATE email_account_signatures SET signature_text='' WHERE account_id='mail-fixture'","UPDATE email_account_signatures SET signature_text='Fixture signature' WHERE account_id='mail-fixture'","employee_sender_signature_missing"),
                            ("UPDATE crm_user_preferences SET default_email_account_id=NULL WHERE user_id='usr_recovery_fixture'","UPDATE crm_user_preferences SET default_email_account_id='mail-fixture' WHERE user_id='usr_recovery_fixture'","no binding"),
                            ("UPDATE customers SET source_primary='Prospect Discovery' WHERE id='purpose'","UPDATE customers SET source_primary=NULL WHERE id='purpose'","recipient_prewrite_research_pending")):
                            with admin.transaction():
                                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp");admin.execute(sql)
                            reject(reason);checks+=1
                            with admin.transaction():
                                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp");admin.execute(undo)
                        # A genuinely linked prospect with current first-party
                        # department buyer proof and the same QEV verdict on both engines.
                        def both(sql,args=()):
                            with admin.transaction():
                                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                                admin.execute(sql.replace("?","%s"),args)
                            local.execute(sql,args);local.commit()
                        import lanjing_intake_dependency_recovery as INDEP
                        import customer_intake as INTAKE
                        # Run original Intake transitions in both engines using
                        # identical synthetic, owner-held customers.
                        with open_runtime(postgres_root=root,postgres_role=INTAKE_ROLE,postgres_password=intake_password,postgres_schema_contract=contract,max_size=1) as intake_pool:
                            label="intake-dependency-fixture"
                            host="intake-fixture.example.invalid"
                            email="buyer@"+host
                            ct="intake-dependency-buyer"
                            ir="intake-dependency-research"
                            both("INSERT INTO customers(id,name,domain,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,?,?,'usr_recovery_fixture','Customer Intake','待背调',1,?)",(label,"Synthetic Intake",host,INTAKE.HOLD))
                            both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,created_at,updated_at) VALUES('intake-dependency-source','usr_recovery_fixture','manual_quick','intake-dependency-fixture','created_hold',?,?,?)",(label,STAMP,STAMP))
                            both("INSERT INTO crm_intake_research_jobs(id,intake_id,customer_id,status,attempts,due_at,created_at,updated_at) VALUES(?,'intake-dependency-source',?,'done',3,?,?,?)",(ir,label,STAMP,STAMP,STAMP))
                            both("INSERT INTO contacts(id,customer_id,email,name,role,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,?,'Fixture Buyer','Purchasing Manager',?,'通过',1,?,0)",(ct,label,email,"Agent官网研究:https://"+host+"/contact",STAMP))
                            both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,last_error,contact_id,updated_at) VALUES(?,'needs_human',3,?,'copy_generation:qev_verification_pending',?,?)",(label,STAMP,ct,STAMP))
                            def intake_run(expected):
                                with patch.object(INDEP,"now_str",return_value=STAMP):
                                    result=intake_reconcile(intake_pool,configured_path=root/"intake-dependency-intents",only_customer=label)
                                    sq=INDEP.reconcile_qev(local);local.commit()
                                assert result==expected and all(sq.get(k)==v for k,v in expected.items()),(result,sq,expected)
                                with admin.transaction():
                                    fields="stage,attempts,last_error,contact_id,next_attempt_at,updated_at"
                                    pg=admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(label,)).fetchone()
                                    assert tuple(pg)==tuple(local.execute("SELECT "+fields+" FROM crm_intake_trial_jobs WHERE customer_id=?",(label,)).fetchone())
                                    assert pg[1]==3
                                return 2
                            both("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(?,'queued',?)",(email,STAMP))
                            checks+=intake_run({"waiting":1})
                            checks+=intake_run({})
                            both("UPDATE crm_qev_verifications SET status='passed',verdict='valid',safe_to_send=1,accept_all=0,disposable=0,checked_at=? WHERE email=?",(STAMP,email))
                            checks+=intake_run({"resumed":1})
                            checks+=intake_run({})
                            def reset_intake():
                                both("UPDATE crm_intake_trial_jobs SET stage='needs_human',contact_id=?,last_error='copy_generation:qev_verification_pending' WHERE customer_id=?",(ct,label))
                            reset_intake()
                            both("UPDATE crm_qev_verifications SET status='uncertain',verdict='unknown' WHERE email=?",(email,))
                            checks+=intake_run({"evidence_review":1})
                            both("UPDATE contacts SET is_do_not_send=1 WHERE id=?",(ct,))
                            checks+=intake_run({"contact_review":1})
                            both("UPDATE contacts SET is_do_not_send=0 WHERE id=?",(ct,))
                            reset_intake()
                            both("UPDATE crm_qev_verifications SET status='blocked',verdict='invalid' WHERE email=?",(email,))
                            checks+=intake_run({"alternative_research":1})
                            with admin.transaction():
                                assert tuple(admin.execute("SELECT status,attempts FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(ir,)).fetchone())==("retry",3);checks+=1
                            checks+=intake_run({})
                            both("INSERT INTO contacts(id,customer_id,email,name,role,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES('intake-dependency-alt',?,?,'Alternative Buyer','Purchasing Manager',?,'通过',1,?,0)",(label,"purchase@"+host,"Agent官网研究:https://"+host+"/contact",STAMP))
                            reset_intake()
                            checks+=intake_run({"alternative_ready":1})
                            with admin.transaction():
                                assert admin.execute("SELECT contact_id FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(label,)).fetchone()[0]=="intake-dependency-alt";checks+=1
                                assert admin.execute("SELECT excluded FROM p3_prospect.customers WHERE id=%s",(label,)).fetchone()[0]==1;checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(label,)).fetchone();checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_qev_api_audit WHERE email=%s",(email,)).fetchone();checks+=1
                            # The selected alternate gets its own original
                            # QEV intent, independent Worker claim and response.
                            both("UPDATE crm_intake_trial_jobs SET stage='needs_human',last_error='copy_generation:qev_verification_pending' WHERE customer_id=?",(label,))
                            checks+=intake_run({"waiting":1})
                            alt_email="purchase@"+host
                            intents=root/"intake-dependency-intents"
                            assert len(list(intents.glob("*.json")))==1;checks+=1
                            with open_runtime(postgres_root=root,postgres_role=WORKER_ROLE,postgres_password=worker_password,postgres_schema_contract=contract,max_size=1) as worker:
                                result=run_isolated(worker,configured_path=intents,limit=1,only_email=alt_email,
                                    mx_resolver=lambda _:("ok",1),
                                    transport=lambda email,key:{"success":True,"email":email,"result":"valid","safe_to_send":True,"accept_all":False,"disposable":False,"role":False,"reason":"fixture"})
                                assert result["verified"]==1 and result["api_calls"]==1,result;checks+=1
                            assert not list(intents.glob("*.json"));checks+=1
                            with admin.transaction():
                                cur=admin.execute("SELECT * FROM p3_prospect.crm_qev_verifications WHERE email=%s",(alt_email,))
                                cols=[x.name for x in cur.description];row=cur.fetchone()
                                local.execute("DELETE FROM crm_qev_verifications WHERE email=?",(alt_email,))
                                local.execute("INSERT INTO crm_qev_verifications("+",".join(cols)+") VALUES("+",".join(["?"]*len(cols))+")",tuple(row[k] for k in cols));local.commit()
                            from postgres_intake_dependency import IntakePort
                            with patch.object(IntakePort,"audit_row",side_effect=RuntimeError("fixture Intake audit rollback")):
                                try:intake_reconcile(intake_pool,configured_path=intents,only_customer=label)
                                except RuntimeError as exc:assert str(exc)=="fixture Intake audit rollback";checks+=1
                                else:raise AssertionError("Intake moved without audit")
                            with admin.transaction():
                                assert admin.execute("SELECT stage FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(label,)).fetchone()[0]==INDEP.WAIT;checks+=1
                            checks+=intake_run({"resumed":1})
                            checks+=intake_run({})
                            with admin.transaction():
                                assert admin.execute("SELECT count(*) FROM p3_prospect.crm_qev_api_audit WHERE email=%s",(alt_email,)).fetchone()[0]==1;checks+=1
                                assert admin.execute("SELECT count(*) FROM p3_prospect.email_outbox WHERE customer_id=%s",(label,)).fetchone()[0]==0;checks+=1
                            # Original commercial evidence projection: no
                            # mocked decision or fabricated ready flag.
                            def business_job(category,site=host,country="Turkey"):
                                both("UPDATE customers SET country=?,updated_at=? WHERE id=?",(country,STAMP,label))
                                findings=json.dumps({"official_evidence":1,"official_findings":[{"site":site,"company_type":category,"application_keywords":[],"product_matches":[]}]})
                                both("UPDATE crm_intake_research_jobs SET status='done',result_json=?,updated_at=? WHERE id=?",(findings,STAMP,ir))
                                both("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',last_error='insufficient_verified_business_category',next_attempt_at=?,updated_at=? WHERE customer_id=?",(STAMP,STAMP,label))
                            def business_run(expected):
                                with patch.object(INDEP,"now_str",return_value=STAMP):
                                    got=intake_reconcile(intake_pool,configured_path=intents,only_customer=label,business=True,limit=3)
                                    want=INDEP.reconcile_business(local,limit=3);local.commit()
                                assert got==expected and want==expected,(got,want,expected)
                                with admin.transaction():
                                    for table,key,ident,fields in (
                                        ("crm_intake_trial_jobs","customer_id",label,"stage,last_error,attempts,next_attempt_at,updated_at"),
                                        ("crm_intake_research_jobs","id",ir,"status,last_error,attempts,due_at,updated_at")):
                                        pg=admin.execute("SELECT "+fields+" FROM p3_prospect."+table+" WHERE "+key+"=%s",(ident,)).fetchone()
                                        sq=local.execute("SELECT "+fields+" FROM "+table+" WHERE "+key+"=?",(ident,)).fetchone()
                                        assert tuple(pg)==tuple(sq) and pg[2]==3,(table,pg,sq)
                                return 3
                            business_job("compounder","unrelated.example.invalid")
                            with intake_pool.transaction(read_only=True) as c:
                                port=IntakePort(c,intents,label)
                                actual=INDEP.category_audit(c,repository=port)
                                assert actual==INDEP.category_audit(local) and actual[0]["route"]=="official_evidence_missing",actual;checks+=1
                                assert INDEP.category_audit(c,owner="usr_other",repository=port)==[];checks+=1
                            checks+=business_run({})
                            with admin.transaction():
                                assert admin.execute("SELECT next_attempt_at FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(label,)).fetchone()[0]==(datetime.fromisoformat(STAMP)+__import__("datetime").timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S");checks+=1
                            business_job("unknown")
                            checks+=business_run({"recrawl":1})
                            # A done result after the original one-off recheck
                            # cannot request another identical recrawl.
                            business_job("unknown")
                            checks+=business_run({})
                            business_job("compounder",country=None)
                            checks+=business_run({"country_recheck":1})
                            business_job("compounder",country=None)
                            checks+=business_run({})
                            business_job("compounder")
                            import lanjing_procurement_contact_research_service as PCR
                            both("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at) VALUES(?,?,'deferred',2,'2099-01-01 00:00:00','intake_business_industry_missing',?,?)",(label,PCR.VERSION,STAMP,STAMP))
                            with patch.object(INDEP,"now_str",return_value=STAMP),patch.object(IntakePort,"wake_procurement",side_effect=RuntimeError("fixture business transaction rollback")):
                                try:intake_reconcile(intake_pool,configured_path=intents,only_customer=label,business=True)
                                except RuntimeError as exc:assert str(exc)=="fixture business transaction rollback";checks+=1
                                else:raise AssertionError("Business recovery committed partial state")
                            with admin.transaction():
                                assert admin.execute("SELECT stage FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(label,)).fetchone()[0]=="category_evidence_waiting";checks+=1
                            checks+=business_run({"resumed":1})
                            with admin.transaction():
                                pg=admin.execute("SELECT status,attempt_count,next_due_at,last_error FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(label,)).fetchone()
                                assert tuple(pg)==("deferred",2,STAMP,"intake_business_evidence_ready");checks+=1
                                assert tuple(pg)==tuple(local.execute("SELECT status,attempt_count,next_due_at,last_error FROM crm_procurement_research WHERE customer_id=?",(label,)).fetchone());checks+=1
                                assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id=%s AND field IN ('v3_intake_country_recheck','v3_intake_category_refresh')",(ir,)).fetchone()[0]==2;checks+=1
                            checks+=business_run({})
                            business_job("compounder")
                            both("UPDATE crm_procurement_research SET next_due_at='2099-01-01 00:00:00',last_error='manual_budget_reserved' WHERE customer_id=?",(label,))
                            checks+=business_run({"resumed":1})
                            with admin.transaction():
                                assert tuple(admin.execute("SELECT next_due_at,last_error,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(label,)).fetchone())==("2099-01-01 00:00:00","manual_budget_reserved",2);checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(label,)).fetchone();checks+=1
                            both("DELETE FROM crm_procurement_research WHERE customer_id=?",(label,))
                            def check_trial_sql():
                                nonlocal checks
                                import lanjing_intake_trial_service as TRIAL
                                prefix="trial-sql-fixture-"
                                labels=("pending","retry-old","retry-future","retry-bad","rejected","exhausted","named","card","manual","grade","preflight","inplace-grade","inplace-natural","sender","blocked","not-due","not-held")
                                future="2099-01-01 00:00:00"
                                for n in labels:
                                    cid=prefix+n
                                    both("INSERT INTO customers(id,name,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,?,?,'Customer Intake',?,1,?)",(cid,n,"usr_recovery_fixture","暂停" if n=="not-held" else "待背调",INTAKE.HOLD))
                                    created=("bad-date" if n=="retry-bad" else "2098-12-31 23:00:00" if n=="retry-future" else "2020-01-01 00:00:00")
                                    both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,created_at,updated_at) VALUES(?,?,'manual_quick',?,'created_hold',?,?,?)",("source-"+cid,"usr_recovery_fixture",cid,cid,created,STAMP))
                                    if n in ("pending","not-held"):continue
                                    stage={"named":"named_priority_redraft","card":"card_first_touch_pending","manual":"manual_first_touch_authorized","grade":"grade_redraft","preflight":"preflight_redraft","inplace-grade":"inplace_grade_redraft","inplace-natural":"inplace_natural_redraft","sender":"retry","blocked":"needs_human","rejected":"needs_human","exhausted":"needs_human","not-due":"pending"}.get(n,"retry")
                                    reason=("copy_generation:provider_copy_rejected" if n in ("rejected","exhausted") else "employee_sender_binding_policy_recovered" if n=="sender" else "fixture")
                                    due=future if n in ("retry-old","retry-future","retry-bad","card","manual","preflight","inplace-grade","inplace-natural","not-due") else STAMP
                                    both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,last_error,updated_at) VALUES(?,?,?,?,?,?)",(cid,stage,3 if n=="exhausted" else 2,due,reason,STAMP))
                                def compare():
                                    with admin.transaction():
                                        fields="customer_id,stage,attempts,last_error,contact_id,outbox_id,next_attempt_at,updated_at"
                                        pg=[tuple(r) for r in admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id LIKE %s ORDER BY customer_id",(prefix+"%",))]
                                        sq=[tuple(r) for r in local.execute("SELECT "+fields+" FROM crm_intake_trial_jobs WHERE customer_id LIKE ? ORDER BY customer_id",(prefix+"%",))]
                                        assert pg==sq,(pg,sq)
                                        return {r[0][len(prefix):]:r for r in pg}
                                with patch.object(TRIAL,"now_str",return_value=STAMP),patch.object(TRIAL,"_time",return_value=datetime.fromisoformat(STAMP)):
                                    with intake_pool.transaction() as c:
                                        port=IntakePort(c,intents)
                                        TRIAL._prepare_trial_jobs(c,repository=port)
                                        TRIAL._normalize_trial_deadline(c,repository=port)
                                    TRIAL._prepare_trial_jobs(local)
                                    TRIAL._normalize_trial_deadline(local);local.commit()
                                    actual=compare();checks+=1
                                    assert actual["pending"][1]=="pending" and "not-held" not in actual;checks+=1
                                    assert actual["rejected"][1:4]==("pending",2,"policy_revision:"+TRIAL.COPY_RECOVERY_VERSION) and actual["exhausted"][1:3]==("needs_human",3);checks+=1
                                    assert actual["retry-old"][6]==STAMP and actual["retry-future"][6]=="2098-12-31 23:30:00" and actual["retry-bad"][6]==future;checks+=1
                                    with intake_pool.transaction() as c:
                                        port=IntakePort(c,intents)
                                        TRIAL._prepare_trial_jobs(c,repository=port)
                                        TRIAL._normalize_trial_deadline(c,repository=port)
                                    TRIAL._prepare_trial_jobs(local);TRIAL._normalize_trial_deadline(local);local.commit()
                                    assert compare()==actual;checks+=1
                                    with intake_pool.transaction(read_only=True) as c:
                                        port=IntakePort(c,intents)
                                        rows=port.trial_rows(STAMP,None)
                                        ordered=[r["customer_id"][len(prefix):] for r in rows if r["customer_id"].startswith(prefix)]
                                        assert ordered[:6]==["named","card","inplace-natural","inplace-grade","grade","preflight"],ordered;checks+=1
                                        assert not any(n in ordered for n in ("not-due","retry-future","retry-bad","blocked","exhausted"));checks+=1
                                        for n in ("named","card","manual","grade","preflight","inplace-grade","inplace-natural","sender","pending","not-due","blocked","not-held","retry-future","retry-old","retry-bad"):
                                            pg=TRIAL._select_trial_job(c,prefix+n,repository=port)
                                            sq=TRIAL._select_trial_job(local,prefix+n)
                                            assert (dict(pg) if pg else None)==(dict(sq) if sq else None),(n,pg,sq);checks+=1
                                    # Original per-owner cap excludes normal work,
                                    # but preserves the original exceptional stage bypass.
                                    from psycopg.types.json import Jsonb
                                    limited={**config,"defaults":{**config["defaults"],"email":1}}
                                    # Fill the existing owner's review queue with a synthetic draft.
                                    both("INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status,sales_owner_user_id) VALUES('trial-sql-cap',?,'fixture@example.invalid','awaiting_approval','awaiting_approval','usr_recovery_fixture')",(prefix+"pending",))
                                    with admin.transaction():
                                        admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(limited),))
                                    with patch.object(LIMITS,"read",return_value=limited):
                                        with intake_pool.transaction(read_only=True) as c:
                                            port=IntakePort(c,intents)
                                            for n,allowed in (("pending",False),("grade",False),("card",False),("named",True),("manual",True),("preflight",True)):
                                                pg=TRIAL._select_trial_job(c,prefix+n,repository=port);sq=TRIAL._select_trial_job(local,prefix+n)
                                                assert bool(pg)==bool(sq)==allowed,(n,pg,sq);checks+=1
                                    with admin.transaction():
                                        admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(config),))
                                    both("DELETE FROM email_outbox WHERE id='trial-sql-cap'")
                                    with intake_pool.transaction() as c:
                                        TRIAL._mark(c,prefix+"pending","retry","x"*500,delay=7,repository=IntakePort(c,intents))
                                    TRIAL._mark(local,prefix+"pending","retry","x"*500,delay=7);local.commit()
                                    after=compare()["pending"];checks+=1
                                    assert after[3]=="x"*420 and after[6]==(datetime.fromisoformat(STAMP)+timedelta(minutes=7)).strftime("%Y-%m-%d %H:%M:%S");checks+=1
                                    with intake_pool.transaction() as c:
                                        TRIAL._mark(c,prefix+"pending","retry","fixture linkage",contact_id=ct,outbox_id="fixture-original-review",repository=IntakePort(c,intents))
                                    TRIAL._mark(local,prefix+"pending","retry","fixture linkage",contact_id=ct,outbox_id="fixture-original-review");local.commit()
                                    with intake_pool.transaction() as c:
                                        TRIAL._mark(c,prefix+"pending","needs_human","fixture preserve",repository=IntakePort(c,intents))
                                    TRIAL._mark(local,prefix+"pending","needs_human","fixture preserve");local.commit()
                                    assert compare()["pending"][4:6]==(ct,"fixture-original-review");checks+=1
                                both("DELETE FROM crm_intake_trial_jobs WHERE customer_id LIKE ?",(prefix+"%",))
                                both("DELETE FROM crm_customer_intake WHERE customer_id LIKE ?",(prefix+"%",))
                                both("DELETE FROM customers WHERE id LIKE ?",(prefix+"%",))
                            check_trial_sql()
                            def check_trial_copy_failure():
                                nonlocal checks
                                import lanjing_intake_trial_service as TRIAL
                                import lanjing_intake_dependency_recovery as DEP
                                from postgres_writer_consistency import acquire
                                cid="trial-failure-fixture";ctid=cid+"-contact";email="buyer@trial-failure.com"
                                both("INSERT INTO customers(id,name,domain,country,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,'Fixture failure','trial-failure.com','Turkey','usr_recovery_fixture','Customer Intake','待背调',1,?)",(cid,INTAKE.HOLD))
                                both("INSERT INTO crm_customer_intake(id,customer_id,owner_user_id,source,request_key,status,created_at,updated_at) VALUES('trial-failure-source',?,'usr_recovery_fixture','manual_quick','trial-failure-source','created_hold',?,?)",(cid,STAMP,STAMP))
                                both("INSERT INTO contacts(id,customer_id,name,role,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,'Fixture Buyer','Purchasing Manager',?,'Agent官网研究:https://trial-failure.com/contact','通过',1,?,0)",(ctid,cid,email,STAMP))
                                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,contact_id,next_attempt_at,updated_at) VALUES(?,'pending',0,?,?,?)",(cid,ctid,STAMP,STAMP))
                                customer=dict(local.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
                                person=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ctid,)).fetchone())
                                with patch.object(TRIAL,"now_str",return_value=STAMP),patch.object(TRIAL,"_time",return_value=datetime.fromisoformat(STAMP)),patch.object(DEP,"now_str",return_value=STAMP):
                                    for origin,attempts,expired,expected,spent in (
                                        ("provider_receipt_unsettled",1,False,"retry",0),
                                        ("provider_receipt_unsettled",2,True,"needs_human",0),
                                        ("qev_verification_pending",2,True,DEP.WAIT,0),
                                        ("qev_uncertain",1,False,DEP.REVIEW,0),
                                        ("provider_result_evidence_review",1,False,"needs_human",0),
                                        ("provider_copy_rejected_cached",0,False,"retry",1),
                                        ("provider_error",2,False,"needs_human",1),
                                        ("provider_copy_rejected",0,True,"needs_human",1)):
                                        both("UPDATE crm_intake_trial_jobs SET stage='pending',last_error=NULL,attempts=?,next_attempt_at=?,updated_at=? WHERE customer_id=?",(attempts,STAMP,STAMP,cid))
                                        trace={"reasons":["synthetic detail"],"provider_hard_risks":["fixture risk"]}
                                        job=dict(local.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,)).fetchone())
                                        with intake_pool.transaction() as c:
                                            port=IntakePort(c,intents);port.qev_repo.admission_lock();acquire(c)
                                            a=TRIAL._settle_copy_failure(c,job,customer,person,origin,trace,expired=expired,repository=port)
                                        b=TRIAL._settle_copy_failure(local,job,customer,person,origin,trace,expired=expired)
                                        assert a==b and a["action"]==expected,(a,b);checks+=1
                                        fields="stage,attempts,last_error,contact_id,next_attempt_at,updated_at"
                                        with admin.transaction():
                                            pg=tuple(admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(cid,)).fetchone())
                                        sq=tuple(local.execute("SELECT "+fields+" FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,)).fetchone())
                                        assert pg==sq and pg[1]==attempts+spent,(pg,sq);checks+=1
                                both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                                both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                                both("DELETE FROM crm_customer_intake WHERE customer_id=?",(cid,))
                                both("DELETE FROM customers WHERE id=?",(cid,))
                            check_trial_copy_failure()

                            def check_trial_mx():
                                nonlocal checks
                                import lanjing_intake_trial_service as TRIAL
                                from postgres_writer_consistency import acquire as fact_fence
                                pending=TRIAL.CONTACT.PENDING_VERIFY_NOTE
                                # Use the same original selected official contact and
                                # explicitly simulated check in both engines.
                                def reset(note=pending,dnc=1):
                                    both("DELETE FROM change_log WHERE entity='contacts' AND entity_id=?",(ct,))
                                    both("UPDATE contacts SET verify_result='待核验',verify_note=?,email_mx=NULL,verified_at=NULL,is_do_not_send=? WHERE id=?",(note,dnc,ct))
                                    both("UPDATE crm_intake_trial_jobs SET stage='pending',last_error=NULL,attempts=2,next_attempt_at=?,updated_at=? WHERE customer_id=?",(STAMP,STAMP,label))
                                def compare(response,personal=False,original=False):
                                    nonlocal checks
                                    with patch.object(TRIAL,"now_str",return_value=STAMP),patch.object(TRIAL,"_time",return_value=datetime.fromisoformat(STAMP)):
                                        with intake_pool.transaction() as c:
                                            fact_fence(c);port=IntakePort(c,intents)
                                            pc=dict(port.contact(label,ct));pc.update(_personal_priority=personal,_original_first=original)
                                            pg,pr=TRIAL._verify_trial_mx(c,label,pc,card_first=original,check_fn=lambda *_a,**_kw:response,repository=port)
                                        sc=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone());sc.update(_personal_priority=personal,_original_first=original)
                                        sq,sr=TRIAL._verify_trial_mx(local,label,sc,card_first=original,check_fn=lambda *_a,**_kw:response)
                                        local.commit()
                                        assert pr==sr,(pr,sr);checks+=1
                                        with admin.transaction():
                                            fields="verify_result,verify_note,email_mx,verified_at,is_do_not_send"
                                            r=tuple(admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE id=%s",(ct,)).fetchone())
                                            assert r==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE id=?",(ct,)).fetchone());checks+=1
                                            fields="stage,last_error,attempts,contact_id,next_attempt_at,updated_at"
                                            j=tuple(admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(label,)).fetchone())
                                            assert j==tuple(local.execute("SELECT "+fields+" FROM crm_intake_trial_jobs WHERE customer_id=?",(label,)).fetchone());checks+=1
                                            fields="field,old_value,new_value,actor,reason"
                                            assert [tuple(x) for x in admin.execute("SELECT "+fields+" FROM p3_prospect.change_log WHERE entity='contacts' AND entity_id=%s ORDER BY id",(ct,))]==[tuple(x) for x in local.execute("SELECT "+fields+" FROM change_log WHERE entity='contacts' AND entity_id=? ORDER BY id",(ct,))];checks+=1
                                        return r,j,pr
                                reset()
                                r,j,pr=compare({"mx_status":"ok","result":"通过"})
                                assert r[0]=="通过" and r[2:]==(1,STAMP,0) and pr is None;checks+=1
                                reset()
                                r,j,pr=compare({"mx_status":"none","result":"无MX"})
                                assert r[0]=="无MX" and r[2]==0 and r[4]==1 and j[1:3]==("official_email_invalid",2);checks+=1
                                reset()
                                r,j,pr=compare({"mx_status":"error","result":"unknown"})
                                assert r[0]=="待核验" and r[4]==1 and j[1:3]==("mx_lookup_temporarily_unavailable",3);checks+=1
                                reset()
                                both("INSERT INTO change_log(entity,entity_id,field,actor,reason,changed_at) VALUES('contacts',?,'is_do_not_send','web','operator restriction',?)",(ct,STAMP))
                                r,j,pr=compare({"mx_status":"ok","result":"通过"})
                                assert r[0]=="待核验" and r[4]==1 and pr["reason"]=="recipient_state_changed";checks+=1
                                reset(TRIAL.CARD_PENDING_NOTE)
                                both("INSERT INTO change_log(entity,entity_id,field,actor,reason,changed_at) VALUES('contacts',?,'is_do_not_send','web',?,?)",(ct,TRIAL.CARD_IMPORT_AUDIT,STAMP))
                                r,j,pr=compare({"mx_status":"ok","result":"通过"},personal=True,original=True)
                                assert r[0]=="通过" and r[4]==0 and "名片个人邮箱" in r[1];checks+=1
                                reset()
                                with patch.object(IntakePort,"trial_audit",side_effect=RuntimeError("fixture MX audit rollback")):
                                    try:
                                        with intake_pool.transaction() as c:
                                            fact_fence(c);port=IntakePort(c,intents)
                                            TRIAL._verify_trial_mx(c,label,dict(port.contact(label,ct)),card_first=False,check_fn=lambda *_a,**_kw:{"mx_status":"ok","result":"通过"},repository=port)
                                    except RuntimeError as exc:assert str(exc)=="fixture MX audit rollback";checks+=1
                                    else:raise AssertionError("MX audit failure committed")
                                with admin.transaction():
                                    assert tuple(admin.execute("SELECT verify_result,is_do_not_send FROM p3_prospect.contacts WHERE id=%s",(ct,)).fetchone())==("待核验",1);checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(label,)).fetchone();checks+=1
                                both("UPDATE contacts SET verify_result='通过',email_mx=1,verified_at=?,is_do_not_send=0 WHERE id=?",(STAMP,ct))
                            check_trial_mx()
                            def check_trial_hard_limits():
                                nonlocal checks
                                import lanjing_intake_trial_service as TRIAL
                                clean_host="trial-hard-fixture.com"
                                saved=dict(local.execute("SELECT * FROM customers WHERE id=?",(label,)).fetchone())
                                saved_contact=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone())
                                both("UPDATE customers SET domain=?,country='Turkey',norm_name='trial-hard-fixture',notes=NULL WHERE id=?",(clean_host,label))
                                recipient="buyer@"+clean_host
                                both("UPDATE contacts SET email=?,source=?,verify_result='通过',email_mx=1,verified_at=?,is_do_not_send=0 WHERE id=?",(recipient,"Agent官网研究:https://"+clean_host+"/contact",STAMP,ct))
                                empty={"restrictions":[],"historical_only":{},"evidence":[],"contacts":[]}
                                def compare(history=empty,ignore=None):
                                    nonlocal checks
                                    with intake_pool.transaction(read_only=True) as c:
                                        port=IntakePort(c,intents)
                                        pc=TRIAL._entry(c,label,repository=port)
                                        got=TRIAL._hard_errors(c,pc,dict(port.contact(label,ct)),history,ignore_active_email_id=ignore,repository=port)
                                    sc=TRIAL._entry(local,label)
                                    want=TRIAL._hard_errors(local,sc,dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone()),history,ignore_active_email_id=ignore)
                                    assert got==want,(got,want);checks+=1
                                    return got
                                assert compare()==[];checks+=1
                                assert any(x.startswith("历史收件人限制：") for x in compare({**empty,"restrictions":[{"severity":"hard_block","channel":"email","address":recipient,"evidence_ref":"fixture-hard"}]}));checks+=1
                                both("INSERT INTO customers(id,name,domain,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES('trial-hard-other','Fixture duplicate',?,'usr_recovery_fixture','Customer Intake','待背调',1,?)",(clean_host,INTAKE.HOLD))
                                both("INSERT INTO contacts(id,customer_id,email,source) VALUES('trial-hard-other-contact','trial-hard-other',?,'fixture')",(recipient,))
                                r=compare()
                                assert "duplicate_company" in r and "recipient_shared_with_another_company" in r;checks+=1
                                both("DELETE FROM contacts WHERE id='trial-hard-other-contact'")
                                both("DELETE FROM customers WHERE id='trial-hard-other'")
                                both("INSERT INTO events(id,customer_id,direction,event_type,channel) VALUES('trial-hard-reply',?,'in','客户回复','email')",(label,))
                                assert "already_contacted_or_replied" in compare();checks+=1
                                both("DELETE FROM activity_attribution WHERE event_id='trial-hard-reply'")
                                both("DELETE FROM events WHERE id='trial-hard-reply'")
                                both("INSERT INTO events(id,customer_id,direction,event_type,channel) VALUES('trial-hard-sent',?,'out','fixture','email')",(label,))
                                assert "already_contacted_or_replied" in compare();checks+=1
                                both("DELETE FROM activity_attribution WHERE event_id='trial-hard-sent'")
                                both("DELETE FROM events WHERE id='trial-hard-sent'")
                                both("INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status,created_at) VALUES('trial-hard-draft',?,?,'draft','awaiting_approval',?)",(label,recipient,STAMP))
                                assert "existing_active_message" in compare();checks+=1
                                assert "existing_active_message" not in compare(ignore="trial-hard-draft");checks+=1
                                both("INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status,created_at) VALUES('trial-hard-other-draft',?,?,'draft','awaiting_approval','2020-01-01 00:00:00')",(label,recipient))
                                assert "existing_active_message" in compare(ignore="trial-hard-draft");checks+=1
                                both("DELETE FROM email_outbox WHERE id='trial-hard-other-draft'")
                                both("UPDATE email_outbox SET status='failed',smtp_status='preflight_refused',delivery_status='blocked_before_smtp' WHERE id='trial-hard-draft'")
                                assert "existing_active_message" not in compare();checks+=1
                                both("DELETE FROM email_outbox WHERE id='trial-hard-draft'")
                                both("INSERT INTO whatsapp_outbox(id,customer_id,status,recipient_name,phone_e164,message,send_at_beijing,content_hash) VALUES('trial-hard-wa',?,'draft','Fixture','+10000000000','Fixture','2026-11-29','fixture')",(label,))
                                assert "existing_active_message" in compare();checks+=1
                                both("DELETE FROM whatsapp_outbox WHERE id='trial-hard-wa'")
                                both("UPDATE customers SET notes='do not contact' WHERE id=?",(label,))
                                assert "explicit_opt_out_in_notes" in compare();checks+=1
                                both("UPDATE customers SET notes=NULL WHERE id=?",(label,))
                                both("UPDATE contacts SET is_do_not_send=1 WHERE id=?",(ct,))
                                assert "official_email_mx_not_verified" in compare();checks+=1
                                both("UPDATE contacts SET is_do_not_send=0 WHERE id=?",(ct,))
                                # Original manual entry criteria (held customer is not released).
                                with intake_pool.transaction(read_only=True) as c:
                                    port=IntakePort(c,intents)
                                    assert TRIAL._entry(c,label,manually_authorized=True,repository=port) is None and TRIAL._entry(local,label,manually_authorized=True) is None;checks+=1
                                both("UPDATE customers SET excluded=0,status='待开发',exclude_reason=NULL WHERE id=?",(label,))
                                with intake_pool.transaction(read_only=True) as c:
                                    port=IntakePort(c,intents)
                                    pg=TRIAL._entry(c,label,manually_authorized=True,repository=port)
                                    sq=TRIAL._entry(local,label,manually_authorized=True)
                                    assert pg and sq and all(pg[k]==sq[k] for k in pg);checks+=1
                                    assert TRIAL._entry(c,label,repository=port) is None and TRIAL._entry(local,label) is None;checks+=1
                                with admin.transaction():
                                    admin.execute("INSERT INTO p3_prospect.lanjing_human_account_decisions(customer_id,decision,actor,reason) VALUES(%s,'exclude','fixture-admin','synthetic fixture cleanup')",(label,))
                                both("UPDATE customers SET excluded=1,status='待背调',exclude_reason=?,domain=?,country=?,norm_name=?,notes=? WHERE id=?",(INTAKE.HOLD,saved["domain"],saved["country"],saved["norm_name"],saved["notes"],label))
                                with admin.transaction():
                                    admin.execute("DELETE FROM p3_prospect.lanjing_human_account_decisions WHERE customer_id=%s",(label,))
                                both("UPDATE contacts SET email=?,source=? WHERE id=?",(saved_contact["email"],saved_contact["source"],ct))
                            check_trial_hard_limits()
                            def check_original_normalization():
                                nonlocal checks
                                import lanjing_intake_trial_service as TRIAL
                                from postgres_writer_consistency import acquire as fact_fence
                                cid="trial-normalize-fixture"
                                source_id="trial-normalize-source"
                                host="trial-normalize.com"
                                existing=[("pending","待核验",None,None,0),("verified","通过",1,STAMP,0),("held","待核验",None,None,1),("operator","待核验",None,None,0),("invalid","无MX",0,None,0),("bounce","待核验",None,None,0)]
                                names=[x[0] for x in existing]+["fresh","missing-card","missing-bounce"]
                                memo="\n".join("- 候选联系人：P0；来源：unverified；姓名：Fixture "+n+"；岗位：Buyer；邮箱："+n+"@"+host+"；说明："+("历史展会名片" if n=="missing-card" else "用户提供原始资料") for n in names)
                                memo+="\n- 候选联系人：P0；来源：third_party；姓名：Unrelated Person；岗位：Buyer；邮箱：unrelated@"+host+"；说明：public web research"
                                both("INSERT INTO customers(id,name,domain,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,?,?,'usr_recovery_fixture','Customer Intake','待背调',1,?)",(cid,"Fixture normalize",host,INTAKE.HOLD))
                                both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,notes,created_at,updated_at) VALUES(?,'usr_recovery_fixture','manual_quick',?,'created_hold',?,?,?,?)",(source_id,cid,cid,memo,STAMP,STAMP))
                                # Keep named material and card evidence on separate records:
                                # the original parser treats every named line in a card memo as card evidence.
                                both("UPDATE crm_customer_intake SET notes=? WHERE id=?",(memo.replace("历史展会名片","public card research"),source_id))
                                both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,notes,created_at,updated_at) VALUES('trial-normalize-card','usr_recovery_fixture','business_card','trial-normalize-card','created_hold',?,?,?,?)",(cid,"历史展会名片\n- 候选联系人：P0；姓名：Fixture missing-card；岗位：Buyer；邮箱：missing-card@"+host,STAMP,STAMP))
                                for n,vr,mx,ts,dnc in existing:
                                    both("INSERT INTO contacts(id,customer_id,name,role,email,source,verify_result,verify_note,email_mx,verified_at,is_do_not_send) VALUES(?,?,?,'Buyer',?,'External Agent API:unverified',?,'original note',?,?,?)",("trial-normalize-"+n,cid,"Fixture "+n,n+"@"+host,vr,mx,ts,dnc))
                                both("INSERT INTO change_log(entity,entity_id,field,actor,reason,changed_at) VALUES('contacts','trial-normalize-operator','is_do_not_send','web','manual restriction',?)",(STAMP,))
                                for n in ("bounce","missing-bounce"):
                                    both("INSERT INTO events(id,customer_id,direction,event_type,channel,bounce_addr) VALUES(?,?,'in','fixture','email',?)",("trial-normalize-"+n,cid,n+"@"+host))
                                def compare():
                                    nonlocal checks
                                    fields="email,name,role,source,verify_result,verify_note,email_mx,verified_at,is_do_not_send,notes"
                                    with admin.transaction():
                                        pg=[tuple(r) for r in admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE customer_id=%s ORDER BY email",(cid,))]
                                        sq=[tuple(r) for r in local.execute("SELECT "+fields+" FROM contacts WHERE customer_id=? ORDER BY email",(cid,))]
                                        assert pg==sq,(pg,sq);checks+=1
                                        fields="c.email,l.field,l.old_value,l.new_value,l.actor,l.reason"
                                        pglogs=[tuple(r) for r in admin.execute("SELECT "+fields+" FROM p3_prospect.change_log l JOIN p3_prospect.contacts c ON c.id=l.entity_id WHERE l.entity='contacts' AND c.customer_id=%s ORDER BY c.email,l.id",(cid,))]
                                        sql_logs=[tuple(r) for r in local.execute("SELECT "+fields+" FROM change_log l JOIN contacts c ON c.id=l.entity_id WHERE l.entity='contacts' AND c.customer_id=? ORDER BY c.email,l.id",(cid,))]
                                        assert pglogs==sql_logs;checks+=1
                                    return {r[0].split("@")[0]:r for r in pg}
                                with patch.object(IntakePort,"original_contact_audit",side_effect=RuntimeError("fixture provenance audit rollback")):
                                    try:
                                        with intake_pool.transaction() as c:
                                            fact_fence(c);TRIAL.normalize_original_contacts(c,cid,repository=IntakePort(c,intents))
                                    except RuntimeError as exc:assert str(exc)=="fixture provenance audit rollback";checks+=1
                                    else:raise AssertionError("Original contact without audit committed")
                                compare()
                                with intake_pool.transaction() as c:
                                    fact_fence(c);ids=[]
                                    got=TRIAL.normalize_original_contacts(c,cid,repository=IntakePort(c,intents),normalized_ids=ids)
                                sq_ids=[]
                                want=TRIAL.normalize_original_contacts(local,cid,normalized_ids=sq_ids);local.commit()
                                assert got==want==len(ids)==len(sq_ids)==3,(got,want,ids,sq_ids);checks+=1
                                r=compare()
                                assert r["fresh"][4:9]==("待核验",TRIAL.CARD_PENDING_NOTE,None,None,0);checks+=1
                                assert r["pending"][3:6]==(TRIAL.ORIGINAL_MATERIAL_PREFIX+source_id,"待核验",TRIAL.CARD_PENDING_NOTE);checks+=1
                                assert r["verified"][3:9]==(TRIAL.ORIGINAL_MATERIAL_PREFIX+source_id,"通过","original note",1,STAMP,0);checks+=1
                                assert all(r[n][3]=="External Agent API:unverified" for n in ("held","operator","invalid","bounce"));checks+=1
                                assert not set(r)&{"missing-card","missing-bounce","unrelated"};checks+=1
                                with intake_pool.transaction() as c:
                                    assert TRIAL.normalize_original_contacts(c,cid,repository=IntakePort(c,intents))==0;checks+=1
                                assert TRIAL.normalize_original_contacts(local,cid)==0;checks+=1
                                both("DELETE FROM change_log WHERE entity='contacts' AND entity_id IN (SELECT id FROM contacts WHERE customer_id=?)",(cid,))
                                both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                                both("DELETE FROM activity_attribution WHERE event_id IN ('trial-normalize-bounce','trial-normalize-missing-bounce')")
                                both("DELETE FROM events WHERE customer_id=?",(cid,))
                                both("DELETE FROM crm_customer_intake WHERE customer_id=?",(cid,))
                                both("DELETE FROM customers WHERE id=?",(cid,))
                            check_original_normalization()
                            for statement in ("UPDATE customers SET excluded=0","UPDATE contacts SET is_do_not_send=0","UPDATE email_outbox SET status='sent'","UPDATE crm_intake_trial_jobs SET customer_id='unauthorized'"):
                                try:
                                    with intake_pool.transaction() as c:c.execute(statement)
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Intake role exceeded scope")
                        # Original Intake research scheduling, before the
                        # historical recovery sweep and network stages.
                        import lanjing_intake_research_service as IR
                        now=datetime.fromisoformat(STAMP)
                        older="2026-11-29 00:00:00"
                        future="2099-01-01 00:00:00"
                        labels_ir=("new","priority","shared","retry","stale","exhausted","cancel","bad-date")
                        with open_runtime(postgres_root=root,postgres_role=IR_ROLE,postgres_password=ir_password,postgres_schema_contract=contract,max_size=2) as ir_pool,patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING"}),patch.object(IR,"now_str",return_value=STAMP):
                            for n in labels_ir:
                                cid="ir-claim-"+n
                                both("INSERT INTO customers(id,name,source_primary,owner_user_id,status,excluded,exclude_reason,country,tz) VALUES(?,?,'Customer Intake','usr_recovery_fixture','待背调',1,?,'Turkey','Europe/Istanbul')",(cid,"Synthetic "+n,INTAKE.HOLD))
                                both("INSERT INTO crm_customer_intake(id,customer_id,owner_user_id,source,request_key,status,created_at,updated_at) VALUES(?,?,'usr_recovery_fixture','manual_quick',?,'created_hold',?,?)",("source-"+cid,cid,cid,"bad-date" if n=="bad-date" else older,STAMP))
                                if n=="new":continue
                                status="running" if n in ("stale","exhausted") else "retry"
                                attempts=3 if n=="exhausted" else 1
                                error="shared_business_recovery_v1" if n=="shared" else "fixture"
                                due=future if n in ("priority","bad-date") else older
                                both("INSERT INTO crm_intake_research_jobs(id,intake_id,customer_id,status,attempts,due_at,last_error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",("job-"+cid,"source-"+cid,cid,status,attempts,due,error,older,older))
                            both("UPDATE customers SET country=NULL WHERE id='ir-claim-priority'")
                            both("INSERT INTO email_outbox(id,customer_id,to_addr,status) VALUES('ir-priority-draft','ir-claim-priority','fixture@example.invalid','awaiting_approval')")
                            both("UPDATE customers SET status='暂停' WHERE id='ir-claim-cancel'")
                            def parity_claim(expected):
                                got=ir_claim(ir_pool,current=now)
                                stamp,created=IR._prepare_due(local,now)
                                found=IR._select_due(local,stamp)
                                job=IR._claim_due(local,found) if found else None
                                local.commit()
                                assert got["action"]==expected and got["enqueued"]==created,(got,expected)
                                if job:
                                    assert got["job"]["id"]==job["id"] and got["job"]["attempts"]==job["attempts"],(got,job)
                                return got.get("job"),job
                            def parity_fail(pg,sq,reason,expected):
                                assert ir_fail(ir_pool,pg,reason,current=now)==IR._mark_failure(local,sq,reason,current=now)==expected
                                local.commit()
                                with admin.transaction():
                                    fields="status,attempts,due_at,last_error,updated_at"
                                    row=admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(pg["id"],)).fetchone()
                                    assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM crm_intake_research_jobs WHERE id=?",(pg["id"],)).fetchone())
                                return 2
                            # The original approval blocker is prioritized even
                            # over new pending; future legacy retry normalizes.
                            pg,sq=parity_claim("claimed")
                            assert pg["customer_id"]=="ir-claim-priority";checks+=2
                            checks+=parity_fail(pg,sq,"fixture timeout","retry")
                            try:ir_fail(ir_pool,pg,"duplicate late result",current=now)
                            except RuntimeError as exc:assert str(exc)=="Intake research selection superseded";checks+=1
                            else:raise AssertionError("Old failure overwrote settled job")
                            with admin.transaction():
                                assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE customer_id='ir-claim-exhausted'").fetchone()[0]=="needs_human";checks+=1
                                assert tuple(admin.execute("SELECT status,attempts,last_error FROM p3_prospect.crm_intake_research_jobs WHERE customer_id='ir-claim-stale'").fetchone())==("retry",1,"worker_interrupted");checks+=1
                                assert admin.execute("SELECT due_at FROM p3_prospect.crm_intake_research_jobs WHERE customer_id='ir-claim-bad-date'").fetchone()[0]==future;checks+=1
                            # Prior failure is rescheduled by original startup
                            # normalization when beyond the original deadline;
                            # make it done here to isolate the next priorities.
                            both("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id='ir-claim-priority'")
                            pg,sq=parity_claim("claimed")
                            assert pg["customer_id"]=="ir-claim-new";checks+=2
                            checks+=parity_fail(pg,sq,"country_missing","needs_human")
                            pg,sq=parity_claim("claimed")
                            assert pg["customer_id"]=="ir-claim-shared";checks+=2
                            checks+=parity_fail(pg,sq,"fixture timeout","retry")
                            both("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id='ir-claim-shared'")
                            # Original selection may pick a no-longer eligible
                            # customer, but claims cancel it without increment.
                            pg,sq=parity_claim("cancelled")
                            assert pg is None and sq is None;checks+=1
                            with admin.transaction():
                                assert tuple(admin.execute("SELECT status,attempts FROM p3_prospect.crm_intake_research_jobs WHERE customer_id='ir-claim-cancel'").fetchone())==("cancelled",1);checks+=1
                            pg,sq=parity_claim("claimed")
                            assert pg["customer_id"]=="ir-claim-retry";checks+=2
                            # Stale result cannot settle a different claim.
                            forged={**pg,"updated_at":older}
                            try:ir_fail(ir_pool,forged,"late result",current=now)
                            except RuntimeError as exc:assert str(exc)=="Intake research selection superseded";checks+=1
                            else:raise AssertionError("Stale attempt accepted")
                            checks+=parity_fail(pg,sq,"fixture timeout","retry")
                            both("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id='ir-claim-retry'")
                            pg,sq=parity_claim("claimed")
                            assert pg["customer_id"]=="ir-claim-stale" and pg["attempts"]==2;checks+=2
                            checks+=parity_fail(pg,sq,"fixture timeout","retry")
                            both("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id='ir-claim-stale'")
                            pg,sq=parity_claim("idle");checks+=1
                            with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LUOKE"}):
                                assert ir_claim(ir_pool,current=now)["action"]=="wrong_company";checks+=1
                            for statement in ("UPDATE customers SET excluded=0","UPDATE contacts SET is_do_not_send=0","UPDATE email_outbox SET status='sent'","UPDATE crm_intake_research_jobs SET result_json='{}'"):
                                try:
                                    with ir_pool.transaction() as c:c.execute(statement)
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Intake research claim role exceeded scope")
                            both("UPDATE crm_intake_research_jobs SET status='retry',last_error='intake_domain_periodic_retry',due_at=? WHERE customer_id='ir-claim-stale'",(STAMP,))
                            pg,sq=parity_claim("claimed")
                            assert pg["customer_id"]=="ir-claim-stale";checks+=1
                            checks+=parity_fail(pg,sq,"official_company_domain_unverified","auto_deferred")
                            both("UPDATE crm_intake_research_jobs SET status='retry',last_error='intake_domain_periodic_retry',due_at=? WHERE customer_id='ir-claim-stale'",(STAMP,))
                            for _ in range(2):
                                both("INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) VALUES('crm_intake_research_jobs','job-ir-claim-stale','periodic_official_domain_refresh',NULL,'fixture','lanjing_intake_research_worker','fixture',?)",(STAMP,))
                            pg,sq=parity_claim("claimed")
                            checks+=parity_fail(pg,sq,"official_company_domain_unverified","evidence_exhausted")
                            both("DELETE FROM change_log WHERE entity_id='job-ir-claim-stale' AND field='periodic_official_domain_refresh'")
                            import crm_contact_research_service as CRS
                            with open_runtime(postgres_root=root,postgres_role=IR_RESULT_ROLE,postgres_password=ir_result_password,postgres_schema_contract=contract,max_size=1) as result_pool:
                                cid="ir-claim-new"
                                host="intake-result.example.invalid"
                                buyer="buyer@"+host
                                both("UPDATE customers SET domain=?,profile_md='Original notes' WHERE id=?",(host,cid))
                                both("UPDATE crm_intake_research_jobs SET status='pending',last_error=NULL,due_at=? WHERE customer_id=?",(STAMP,cid))
                                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,attempts,updated_at) VALUES(?,'category_evidence_waiting',?,2,?)",(cid,future,STAMP))
                                pg,sq=parity_claim("claimed")
                                assert pg["customer_id"]==cid;checks+=1
                                raw={"website":"https://"+host,"contact_research_status":"contact_found","company_type":"compounder",
                                    "application_keywords":["polymer compounding"],"pages":[{"url":"https://"+host+"/contact","text":"Synthetic manufacturer of engineering plastic compounds. Purchasing Manager Fixture Buyer "+buyer,"links":[]}],
                                    "contacts":[{"name":"Fixture Buyer","job_title":"Purchasing Manager","email":buyer,"source_url":"https://"+host+"/contact","source_type":"company_contact_page","source_text":"Purchasing Manager Fixture Buyer "+buyer,"role_type":"procurement","verification_status":"discovered"}],
                                    "matches":[],"errors":[]}
                                def finish(data=raw):
                                    return settle_official_isolated(result_pool,pg,fixture_pages={host:data},current=now)
                                with admin.transaction():
                                    counter_before=admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='contacts'").fetchone()[0]
                                with patch.object(IRResultPort,"complete",side_effect=RuntimeError("fixture result rollback")):
                                    try:finish()
                                    except RuntimeError as exc:assert str(exc)=="fixture result rollback";checks+=1
                                    else:raise AssertionError("Partial research writes committed")
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                    assert admin.execute("SELECT profile_md FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()[0]=="Original notes";checks+=1
                                    assert admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='contacts'").fetchone()[0]==counter_before;checks+=1
                                    assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()[0]=="running";checks+=1
                                bad={**raw,"pages":[{"url":"https://unrelated.example.invalid","text":"unrelated"}]}
                                try:finish(bad)
                                except PendingMigration:checks+=1
                                else:raise AssertionError("Off-domain evidence accepted")
                                with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")),patch.object(CRS.PWR,"research_website",side_effect=AssertionError("Live crawl")):
                                    answer=finish()
                                assert answer=={"action":"researched","created_contacts":1,"official_evidence":1,"sent":False,"outbound_created":False},answer;checks+=1
                                sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda site,products:deepcopy(raw),allow_official_referral=True,allow_intake_hold=True)
                                IR._persist_official_result(local,sq,IR._valid_customer(local,cid),sq_result,[],current=now);local.commit()
                                with admin.transaction():
                                    fields="status,attempts,last_error,result_json,updated_at"
                                    row=admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()
                                    assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM crm_intake_research_jobs WHERE customer_id=?",(cid,)).fetchone());checks+=1
                                    fields="name,role,role_class,email,email_type,is_do_not_send,verify_result,verified_at,email_mx,source,verify_note,notes"
                                    row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                    assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE customer_id=?",(cid,)).fetchone());checks+=1
                                    assert row[5:9]==(0,"待核验",None,None);checks+=1
                                    assert admin.execute("SELECT profile_md FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()[0]==local.execute("SELECT profile_md FROM customers WHERE id=?",(cid,)).fetchone()[0];checks+=1
                                    assert tuple(admin.execute("SELECT stage,next_attempt_at,attempts FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(cid,)).fetchone())==("category_evidence_waiting",STAMP,2);checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                try:finish()
                                except RuntimeError as exc:assert str(exc)=="Intake research selection superseded";checks+=1
                                else:raise AssertionError("Duplicate settlement accepted")
                                # Existing exact contact reuses original no-op and
                                # provenance/identity branches without a new CON.
                                both("UPDATE crm_intake_research_jobs SET status='pending',last_error=NULL,due_at=? WHERE customer_id=?",(STAMP,cid))
                                pg,sq=parity_claim("claimed")
                                both("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_ir_changed','ir_changed_fixture','Fixture changed owner','sales')")
                                both("UPDATE customers SET owner_user_id='usr_ir_changed' WHERE id=?",(cid,))
                                try:finish()
                                except PendingMigration as exc:assert "identity changed" in str(exc);checks+=1
                                else:raise AssertionError("Changed owner accepted")
                                both("UPDATE customers SET owner_user_id='usr_recovery_fixture' WHERE id=?",(cid,))
                                both("DELETE FROM crm_users WHERE id='usr_ir_changed'")
                                assert finish()["created_contacts"]==0;checks+=1
                                sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda site,products:deepcopy(raw),allow_official_referral=True,allow_intake_hold=True)
                                IR._persist_official_result(local,sq,IR._valid_customer(local,cid),sq_result,[],current=now);local.commit()
                                with admin.transaction():
                                    assert admin.execute("SELECT count(*) FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()[0]==1;checks+=1
                                    assert admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='contacts'").fetchone()[0]==counter_before+1;checks+=1
                                # Original external-source exact mailbox recovery:
                                # no permission/verified-state upgrade and no extra network.
                                both("UPDATE contacts SET source='External Agent API:fixture',verify_note='external_agent_unverified_needs_research',is_do_not_send=1,email_mx=1,verified_at=?,notes='Original external clue' WHERE customer_id=?",(STAMP,cid))
                                both("UPDATE crm_intake_research_jobs SET status='pending',last_error=NULL,due_at=? WHERE customer_id=?",(STAMP,cid))
                                pg,sq=parity_claim("claimed")
                                with patch.object(IRResultPort,"audit_row",side_effect=RuntimeError("fixture source audit rollback")):
                                    try:finish()
                                    except RuntimeError as exc:assert str(exc)=="fixture source audit rollback";checks+=1
                                    else:raise AssertionError("Source changed without audit")
                                with admin.transaction():
                                    assert tuple(admin.execute("SELECT source,is_do_not_send,email_mx,verified_at FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone())==("External Agent API:fixture",1,1,STAMP);checks+=1
                                assert finish()["created_contacts"]==0;checks+=1
                                sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda site,products:deepcopy(raw),allow_official_referral=True,allow_intake_hold=True)
                                IR._persist_official_result(local,sq,IR._valid_customer(local,cid),sq_result,[],current=now);local.commit()
                                with admin.transaction():
                                    fields="source,verify_note,is_do_not_send,verify_result,email_mx,verified_at,notes"
                                    row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                    assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE customer_id=?",(cid,)).fetchone());checks+=1
                                    assert tuple(row[2:6])==(1,"待核验",None,None) and row[0].startswith("Agent官网研究:");checks+=1
                                    assert json.loads(admin.execute("SELECT result_json FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()[0])["imported_mailbox_source_recovered"]==1;checks+=1
                                # Human restriction prevents source recovery;
                                # named identity evidence is independently
                                # handled by the original same-mailbox rule.
                                named="fixture.buyer@"+host
                                both("UPDATE contacts SET email=?,name=NULL,role=NULL,role_class=NULL,email_type='unknown',source='External Agent API:fixture',verify_note='external_agent_unverified_needs_research' WHERE customer_id=?",(named,cid))
                                both("INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) SELECT 'contacts',id,'is_do_not_send','0','1','web','fixture operator hold',? FROM contacts WHERE customer_id=?",(STAMP,cid))
                                both("UPDATE crm_intake_research_jobs SET status='pending',last_error=NULL,due_at=? WHERE customer_id=?",(STAMP,cid))
                                pg,sq=parity_claim("claimed")
                                named_raw=deepcopy(raw)
                                excerpt="Fixture Buyer · Purchasing Manager · "+named
                                named_raw["pages"]=[{"url":"https://"+host+"/team","text":excerpt,"links":[]}]
                                named_raw["contacts"]=[{"name":"Fixture Buyer","job_title":"Purchasing Manager","email":named,"source_url":"https://"+host+"/team","source_type":"company_team_page","source_text":excerpt,"role_type":"procurement","verification_status":"discovered"}]
                                assert finish(named_raw)["created_contacts"]==0;checks+=1
                                sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda site,products:deepcopy(named_raw),allow_official_referral=True,allow_intake_hold=True)
                                IR._persist_official_result(local,sq,IR._valid_customer(local,cid),sq_result,[],current=now);local.commit()
                                with admin.transaction():
                                    fields="name,role,role_class,email_type,source,verify_result,is_do_not_send,verified_at,email_mx,notes"
                                    row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                    assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE customer_id=?",(cid,)).fetchone());checks+=1
                                    assert tuple(row[:4])==("Fixture Buyer","Purchasing Manager","采购","named"),row;checks+=1
                                    assert tuple(row[4:9])==("External Agent API:fixture","待核验",1,None,None);checks+=1
                                    assert admin.execute("SELECT count(*) FROM p3_prospect.change_log l JOIN p3_prospect.contacts t ON l.entity_id=t.id WHERE t.customer_id=%s AND l.actor='crm_contact_research' AND l.field='name'",(cid,)).fetchone()[0]==1;checks+=1
                                both("UPDATE contacts SET email=? WHERE customer_id=?",(buyer,cid))
                                # Exact original history path: no link returns
                                # without MX; a linked technically held Intake
                                # customer is rejected by original restrictions
                                # even if its historical archive is clean.
                                from lanjing_legacy_card_contact_sync import PREFIX as LEGACY_PREFIX,HOLD as LEGACY_HOLD
                                import sqlite3
                                import customer_knowledge_projection as KP
                                import customer_knowledge_service as KNOWLEDGE
                                import emailcheck
                                from postgres_recovery_history import IsolatedKnowledge
                                local.execute("CREATE TABLE IF NOT EXISTS lanjing_history_links(lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT,shared_identity_id TEXT,verified_by TEXT,linked_at TEXT)")
                                local.execute("CREATE TABLE IF NOT EXISTS lanjing_country_release_audit(customer_id TEXT PRIMARY KEY,release_policy TEXT)")
                                local.commit()
                                both("UPDATE contacts SET source=?,verify_note=? WHERE customer_id=?",(LEGACY_PREFIX+"fixture",LEGACY_HOLD,cid))
                                def historical_claim():
                                    both("UPDATE crm_intake_research_jobs SET status='pending',last_error=NULL,due_at=? WHERE customer_id=?",(STAMP,cid))
                                    return parity_claim("claimed")
                                pg,sq=historical_claim()
                                with patch.object(emailcheck,"check",side_effect=AssertionError("History must not call live MX")) as mx,patch.object(KNOWLEDGE,"history",side_effect=AssertionError("No-link path must not load archive")) as read:
                                    assert finish()["created_contacts"]==0;checks+=1
                                    sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda site,products:deepcopy(raw),allow_official_referral=True,allow_intake_hold=True)
                                    IR._persist_official_result(local,sq,IR._valid_customer(local,cid),sq_result,[],current=now);local.commit()
                                    assert mx.call_count==read.call_count==0;checks+=1
                                archive_ir=root/"fixture_knowledge.sqlite"
                                with closing(sqlite3.connect(archive_ir)) as archive:
                                    archive.executescript(KP.SCHEMA)
                                    archive.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) VALUES('KID:CUS-99996','CUS-99996','Fixture Intake','fixtureintake',?)",(host,))
                                    archive.commit()
                                ir_knowledge=IsolatedKnowledge(archive_ir,root=root)
                                both("INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id,shared_identity_id,verified_by,linked_at) VALUES(?,'CUS-99996','KID:CUS-99996','fixture',?)",(cid,STAMP))
                                pg,sq=historical_claim()
                                try:finish()
                                except PendingMigration as exc:assert "isolated historical evidence" in str(exc);checks+=1
                                else:raise AssertionError("Implicit archive access accepted")
                                with admin.transaction():
                                    assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()[0]=="running";checks+=1
                                # Supply a clean archive, then hard-blocked archive.
                                for restricted in (False,True):
                                    if restricted:
                                        with closing(sqlite3.connect(archive_ir)) as archive:
                                            archive.execute("INSERT INTO contact_restrictions(restriction_id,customer_identity_id,channel,address,category,severity,evidence_ref) VALUES('fixture-hard','KID:CUS-99996','email',?,'bounce','hard_block','fixture-ref')",(buyer,))
                                            archive.commit()
                                        pg,sq=historical_claim()
                                    with patch.object(KNOWLEDGE,"TARGET_FILE",archive_ir),patch.object(emailcheck,"check",side_effect=AssertionError("History must not call live MX")) as mx:
                                        actual=settle_official_isolated(result_pool,pg,fixture_pages={host:raw},current=now,knowledge=ir_knowledge)
                                        sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda site,products:deepcopy(raw),allow_official_referral=True,allow_intake_hold=True)
                                        IR._persist_official_result(local,sq,IR._valid_customer(local,cid),sq_result,[],current=now);local.commit()
                                        assert actual["action"]=="researched" and actual["created_contacts"]==0 and sq_result["verified_historical_contact_count"]==0 and mx.call_count==0;checks+=1
                                    with admin.transaction():
                                        fields="source,verify_note,is_do_not_send,verify_result,email_mx,verified_at"
                                        row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                        assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE customer_id=?",(cid,)).fetchone());checks+=1
                                        assert tuple(row)==(LEGACY_PREFIX+"fixture",LEGACY_HOLD,1,"待核验",None,None);checks+=1
                                both("DELETE FROM lanjing_history_links WHERE lanjing_customer_id=?",(cid,))
                                archive_ir.unlink()
                                # Keep previously stored evidence after an
                                # unsuccessful category supplement.
                                both("UPDATE crm_intake_research_jobs SET status='retry',last_error='official_sector_catalogue_retry',due_at=? WHERE customer_id=?",(STAMP,cid))
                                pg,sq=parity_claim("claimed")
                                empty={"website":"https://"+host,"contact_research_status":"no_contact_found","pages":[],"contacts":[],"errors":[]}
                                assert finish(empty)["action"]=="category_evidence_wait";checks+=1
                                with admin.transaction():
                                    row=admin.execute("SELECT status,last_error,result_json FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()
                                    assert row[0]=="done" and row[1].startswith("category_supplement_failed:") and json.loads(row[2])["official_evidence"]==1;checks+=1
                                for stmt in ("UPDATE customers SET excluded=0","UPDATE contacts SET is_do_not_send=0","UPDATE contacts SET email_mx=1","UPDATE contacts SET verified_at='fixture'","UPDATE contacts SET verify_result='通过'","UPDATE email_outbox SET status='sent'","UPDATE crm_intake_research_jobs SET attempts=0","SELECT allocate_display_id('email_outbox')"):
                                    try:
                                        with result_pool.transaction() as c:c.execute(stmt)
                                    except errors.InsufficientPrivilege:checks+=1
                                    else:raise AssertionError("Intake result privilege exceeded")
                                try:
                                    with result_pool.transaction() as c:
                                        c.execute("INSERT INTO contacts(id,customer_id,source,verify_result,is_do_not_send,is_primary,is_fallback) VALUES('ir-invalid-write',%s,'Agent官网研究:https://fixture.invalid','通过',0,0,0)",(cid,))
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Verified insert permitted")
                                both("DELETE FROM change_log WHERE entity='contacts' AND entity_id IN (SELECT id FROM contacts WHERE customer_id=?)",(cid,))
                                both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                                both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                                with admin.transaction():
                                    admin.execute("UPDATE p3_prospect.display_id_counters SET n=%s WHERE entity='contacts'",(counter_before,))
                            # Original domain and country acceptance rules:
                            # explicit synthetic resolver output, no search.
                            import lanjing_intake_dependency_recovery as IDDEP
                            with open_runtime(postgres_root=root,postgres_role=IR_RESULT_ROLE,postgres_password=ir_result_password,postgres_schema_contract=contract,max_size=1) as result_pool,patch.object(IDDEP,"now_str",return_value=STAMP):
                                cid="ir-claim-new"
                                host="intake-identity-fixture.com"
                                home="https://"+host+"/"
                                good={"status":"verified","resolution":{"domain":host,"confidence":"high","evidence":{"homepage_match":True,"website_pages_checked":1,"office_geo":{"source_url":home,"country":"Turkey","tz":"Europe/Istanbul","evidence_kind":"verified_first_party_office_address","excerpt":"Synthetic office address"}}},"diagnostics":{"search_calls":1}}
                                def identity_claim(domain,country,tz,error=None):
                                    both("UPDATE customers SET domain=?,country=?,tz=? WHERE id=?",(domain,country,tz,cid))
                                    both("UPDATE crm_intake_research_jobs SET status='pending',last_error=?,due_at=?,result_json=? WHERE customer_id=?",(error,STAMP,'{"official_evidence":1,"official_findings":[{"site":"fixture"}]}',cid))
                                    return parity_claim("claimed")
                                def identity_run(fixture,expected):
                                    got=settle_identity_isolated(result_pool,pg,fixture_resolution=fixture,current=now)
                                    cust=IR._valid_customer(local,cid)
                                    if sq["last_error"]=="v3_intake_country_recheck":
                                        geo=IDDEP.recover_known_domain_country(local,cust,resolver=lambda *a,**k:deepcopy(fixture))
                                        local.execute("UPDATE crm_intake_research_jobs SET status='done',last_error=?,updated_at=? WHERE id=?",(None if geo["ok"] else geo["reason"],STAMP,sq["id"]))
                                        if geo["ok"]:local.execute("UPDATE crm_intake_trial_jobs SET next_attempt_at=? WHERE customer_id=? AND stage='category_evidence_waiting'",(STAMP,cid))
                                        assert got["reason"]==geo["reason"]
                                    else:
                                        resolved=IR.resolve_missing_domain(local,cust,resolver=lambda *a,**k:deepcopy(fixture))
                                        history=IR._persist_domain_resolution(local,sq["id"],resolved)
                                        if resolved["ok"]:assert got["job"]["domain_resolution_history"]==history
                                        else:assert got["reason"]==resolved["reason"] and IR._mark_failure(local,sq,resolved["reason"],current=now)==got["action"]
                                    local.commit()
                                    assert got["action"]==expected,got
                                    with admin.transaction():
                                        for tab,key,fields in (("customers","id","domain,country,tz,excluded,status"),("crm_intake_research_jobs","customer_id","status,attempts,last_error,result_json,updated_at")):
                                            assert tuple(admin.execute("SELECT "+fields+" FROM p3_prospect."+tab+" WHERE "+key+"=%s",(cid,)).fetchone())==tuple(local.execute("SELECT "+fields+" FROM "+tab+" WHERE "+key+"=?",(cid,)).fetchone())
                                    return got
                                both("UPDATE crm_customer_intake SET evidence_json=? WHERE customer_id=?",(json.dumps([home]),cid))
                                pg,sq=identity_claim(None,None,None)
                                weak=deepcopy(good);weak["resolution"]["confidence"]="low"
                                assert identity_run(weak,"needs_human")["reason"]=="official_company_domain_unverified";checks+=3
                                pg,sq=identity_claim(None,None,None)
                                nogeo=deepcopy(good);nogeo["resolution"]["evidence"].pop("office_geo")
                                assert identity_run(nogeo,"needs_human")["reason"]=="first_party_office_geo_unverified";checks+=3
                                both("INSERT INTO customers(id,name,domain,excluded,status) VALUES('ir-domain-collision','Synthetic collision',?,1,'待背调')",(host,))
                                pg,sq=identity_claim(None,None,None)
                                assert identity_run(good,"needs_human")["reason"]=="official_domain_conflicts_with_existing_customer";checks+=3
                                both("DELETE FROM customers WHERE id='ir-domain-collision'")
                                both("INSERT INTO contacts(id,customer_id,email,source) VALUES('ir-domain-card',?,'buyer@different-card-fixture.com','Customer Intake business card:fixture')",(cid,))
                                pg,sq=identity_claim(None,None,None)
                                assert identity_run(good,"needs_human")["reason"]=="card_country_hint_official_identity_mismatch";checks+=3
                                both("DELETE FROM contacts WHERE id='ir-domain-card'")
                                pg,sq=identity_claim(None,None,None)
                                with patch.object(IRResultPort,"audit_row",side_effect=RuntimeError("fixture identity audit rollback")):
                                    try:settle_identity_isolated(result_pool,pg,fixture_resolution=good,current=now)
                                    except RuntimeError as exc:assert str(exc)=="fixture identity audit rollback";checks+=1
                                    else:raise AssertionError("Identity audit failure committed")
                                with admin.transaction():
                                    assert admin.execute("SELECT domain FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()[0] is None;checks+=1
                                accepted=identity_run(good,"domain_verified");checks+=3
                                assert accepted["job"]["customer_snapshot"]["domain"]==host;checks+=1
                                # The same claim can continue after the domain
                                # commit, retaining original bounded diagnostics.
                                raw={"website":home,"contact_research_status":"no_contact_found","pages":[{"url":home,"text":"Synthetic engineering polymer compound manufacturing business.","links":[]}],"contacts":[],"errors":[]}
                                answer=settle_official_isolated(result_pool,accepted["job"],fixture_pages={host:raw},current=now)
                                assert answer["action"]=="researched";checks+=1
                                with admin.transaction():
                                    assert json.loads(admin.execute("SELECT result_json FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()[0])["domain_resolution_attempts"]==accepted["job"]["domain_resolution_history"];checks+=1
                                pg,sq=identity_claim(host,None,"Europe/Paris","v3_intake_country_recheck")
                                invalid=deepcopy(good);invalid["resolution"]["evidence"]["office_geo"]["tz"]="Not/AZone"
                                assert identity_run(invalid,"country_evidence_wait")["reason"]=="invalid_office_timezone";checks+=3
                                pg,sq=identity_claim(host,None,"Europe/Paris","v3_intake_country_recheck")
                                assert identity_run(good,"country_verified")["reason"]=="country_verified";checks+=3
                                with admin.transaction():
                                    assert tuple(admin.execute("SELECT country,tz,excluded FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone())==("Turkey","Europe/Paris",1);checks+=1
                                    assert json.loads(admin.execute("SELECT result_json FROM p3_prospect.crm_intake_research_jobs WHERE customer_id=%s",(cid,)).fetchone()[0])["official_evidence"]==1;checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                both("DELETE FROM change_log WHERE entity_id=? OR entity_id=?",(cid,pg["id"]))
                            # Original 13 bounded requeue strategies, with
                            # positive transitions, duplicate audit and parity.
                            from postgres_intake_research_claim import recover_strategies_isolated
                            from postgres_writer_consistency import acquire as fact_fence
                            from postgres_intake_recovery_queries import STRATEGIES
                            cid="ir-claim-new"
                            recovery_jid=pg["id"]
                            both("UPDATE crm_customer_intake SET notes='Business card 名片. 候选联系人：P3；姓名：S.J.LEE / fixture；岗位：Manager；masterbatch' WHERE customer_id=?",(cid,))
                            both("UPDATE customers SET domain=NULL,country='South Korea',tz=NULL WHERE id=?",(cid,))
                            def recovery_seed(status,error,attempts=3,payload=None,due=future):
                                both("UPDATE crm_intake_research_jobs SET status=?,last_error=?,attempts=?,due_at=?,result_json=?,updated_at=? WHERE id=?",(status,error,attempts,due,json.dumps(payload or {}),STAMP,recovery_jid))
                            def recover_one(name,expected):
                                fn=getattr(IR,name)
                                kw={"current":now} if name in ("requeue_periodic_domain_refresh","requeue_automatic_contact_refresh") else {}
                                with ir_pool.transaction() as c:
                                    fact_fence(c)
                                    got=fn(c,repository=IRPort(c),**kw)
                                want=fn(local,**kw);local.commit()
                                assert got==want==expected,(name,got,want,expected)
                                with admin.transaction():
                                    fields="status,attempts,last_error,due_at,result_json,updated_at"
                                    assert tuple(admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone())==tuple(local.execute("SELECT "+fields+" FROM crm_intake_research_jobs WHERE id=?",(recovery_jid,)).fetchone())
                                    fields="field,old_value,new_value,actor,reason"
                                    assert [tuple(r) for r in admin.execute("SELECT "+fields+" FROM p3_prospect.change_log WHERE entity_id=%s ORDER BY id",(recovery_jid,))]==[tuple(r) for r in local.execute("SELECT "+fields+" FROM change_log WHERE entity_id=? ORDER BY id",(recovery_jid,))]
                                return 3
                            recovery_seed("auto_deferred","official_company_domain_unverified",5)
                            with patch.object(IRPort,"recovery_audit",side_effect=RuntimeError("fixture recovery audit rollback")):
                                try:recover_strategies_isolated(ir_pool,current=now)
                                except RuntimeError as exc:assert str(exc)=="fixture recovery audit rollback";checks+=1
                                else:raise AssertionError("Recovery audit failed without rollback")
                            with admin.transaction():
                                assert tuple(admin.execute("SELECT status,attempts FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone())==("auto_deferred",5);checks+=1
                            checks+=recover_one("requeue_korean_local_registry_strategy",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",5)
                            checks+=recover_one("requeue_korean_local_registry_strategy",[])
                            checks+=recover_one("requeue_korean_card_context_once",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",5)
                            checks+=recover_one("requeue_korean_card_context_once",[])
                            both("UPDATE customers SET country=NULL WHERE id=?",(cid,))
                            both("INSERT INTO contacts(id,customer_id,email,source) VALUES('ir-recovery-card',?,'buyer@synthetic-recovery.co.kr','Customer Intake business card:fixture')",(cid,))
                            recovery_seed("needs_human","country_missing",1)
                            checks+=recover_one("requeue_card_country_hint_once",[cid])
                            recovery_seed("needs_human","country_missing",1)
                            checks+=recover_one("requeue_card_country_hint_once",[])
                            checks+=recover_one("requeue_unresearched_country_once",[cid])
                            recovery_seed("needs_human","country_missing",1)
                            checks+=recover_one("requeue_unresearched_country_once",[])
                            data={"domain_resolution_attempts":[{"reason":"country_missing"},{"reason":"official_company_domain_unverified","source_fetches":0}]}
                            recovery_seed("needs_human","official_company_domain_unverified",3,data)
                            checks+=recover_one("requeue_card_direct_site_once",[cid])
                            data["domain_resolution_attempts"].append({"source_evidence":[{"url":"https://synthetic-recovery.co.kr/","error_code":"evidence_dns_resolved_non_public_address"}]})
                            recovery_seed("needs_human","official_company_domain_unverified",4,data)
                            checks+=recover_one("requeue_card_fakeip_doh_once",[cid])
                            recovery_seed("needs_human","official_company_domain_unverified",4,data)
                            checks+=recover_one("requeue_card_fakeip_doh_once",[])
                            both("DELETE FROM contacts WHERE id='ir-recovery-card'")
                            recovery_seed("needs_human","official_company_domain_unverified",4)
                            checks+=recover_one("requeue_alternate_domain_search",[cid])
                            recovery_seed("needs_human","official_company_domain_unverified",4)
                            checks+=recover_one("requeue_alternate_domain_search",[])
                            recovery_seed("auto_deferred","official_company_domain_unverified",4)
                            checks+=recover_one("requeue_periodic_domain_refresh",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",5,due=older)
                            checks+=recover_one("requeue_periodic_domain_refresh",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",6,due=older)
                            checks+=recover_one("requeue_periodic_domain_refresh",[])
                            both("UPDATE customers SET domain='fixture-recovery.example.invalid',country='Turkey' WHERE id=?",(cid,))
                            recovery_seed("needs_human","needs_manual_review:403 Forbidden")
                            checks+=recover_one("requeue_official_403_www_recovery",[cid])
                            recovery_seed("needs_human","needs_manual_review:403 Forbidden",4)
                            checks+=recover_one("requeue_official_403_www_recovery",[])
                            checks+=recover_one("requeue_official_sitemap_recovery",[cid])
                            recovery_seed("needs_human","403 Forbidden",5)
                            checks+=recover_one("requeue_official_sitemap_recovery",[])
                            recovery_seed("needs_human","official document exceeds size cap",3)
                            checks+=recover_one("requeue_official_oversize_recovery",[cid])
                            recovery_seed("needs_human","official document exceeds size cap",4)
                            checks+=recover_one("requeue_official_oversize_recovery",[])
                            checks+=recover_one("requeue_official_semantic_extraction_recovery",[cid])
                            recovery_seed("needs_human","official document exceeds size cap",5)
                            checks+=recover_one("requeue_official_semantic_extraction_recovery",[])
                            recovery_seed("done",None,8)
                            both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,last_error,next_attempt_at,updated_at) VALUES(?,'auto_deferred_no_contact','official_contact_missing_or_suppressed',?,?)",(cid,future,STAMP))
                            both("INSERT INTO contacts(id,customer_id,email,source,verify_note,verify_result,is_do_not_send) VALUES('ir-recovery-render',?,'info@fixture-recovery.example.invalid','External Agent API:fixture','external_agent_unverified_needs_research','待核验',1)",(cid,))
                            both("INSERT INTO change_log(entity,entity_id,field,new_value,actor,reason,changed_at) VALUES('crm_intake_research_jobs',?,'official_locale_homepage_recovery','fixture','test','fixture',?)",(recovery_jid,STAMP))
                            checks+=recover_one("requeue_rendered_locale_footer_gap",[cid])
                            recovery_seed("done",None,9)
                            checks+=recover_one("requeue_rendered_locale_footer_gap",[])
                            # Run the integrated subset; all one-time budgets
                            # have already been exhausted for these fixtures.
                            actual=recover_strategies_isolated(ir_pool,current=now)
                            expected={name:getattr(IR,name)(local,**({"current":now} if name in ("requeue_periodic_domain_refresh","requeue_automatic_contact_refresh") else {})) for name in STRATEGIES};local.commit()
                            assert actual==expected and not any(actual.values()),(actual,expected);checks+=1
                            with admin.transaction():
                                assert tuple(admin.execute("SELECT excluded,status FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone())==(1,"待背调");checks+=1
                                assert tuple(admin.execute("SELECT verify_result,is_do_not_send FROM p3_prospect.contacts WHERE id='ir-recovery-render'").fetchone())==("待核验",1);checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                            both("DELETE FROM contacts WHERE id='ir-recovery-render'")
                            both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                            both("DELETE FROM change_log WHERE entity_id=?",(recovery_jid,))
                            # Positive and repeated-settlement cases for the JSON
                            # strategies. Keep the same fixed source/time in both DBs.
                            both("UPDATE customers SET domain=NULL,country='South Korea',name='Korea ABC Co., Ltd.' WHERE id=?",(cid,))
                            candidate={"domain_resolution_attempts":[{"rejected":[{"url":"https://korabc.co.kr/","reason":"weak_search_identity_match"}]}]}
                            recovery_seed("auto_deferred","official_company_domain_unverified",6,candidate)
                            checks+=recover_one("requeue_localized_weak_domain_candidate",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",6,candidate)
                            checks+=recover_one("requeue_localized_weak_domain_candidate",[])
                            checks+=recover_one("requeue_short_company_name_site_path_recovery",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",7,candidate)
                            checks+=recover_one("requeue_country_tld_prior_candidate_once",[cid])
                            recovery_seed("auto_deferred","official_company_domain_unverified",7,candidate)
                            checks+=recover_one("requeue_country_tld_prior_candidate_once",[])
                            both("UPDATE crm_customer_intake SET evidence_json=? WHERE customer_id=?",(json.dumps(["https://korabc.co.kr/"]),cid))
                            source_id="source-"+cid
                            both("INSERT INTO change_log(entity,entity_id,field,new_value,actor,reason,changed_at) VALUES('crm_customer_intake',?,'evidence_urls','fixture','test','fixture',?)",(source_id,STAMP))
                            recovery_seed("needs_human","official_company_domain_unverified",7)
                            checks+=recover_one("requeue_corrected_intake_inputs",[cid])
                            recovery_seed("needs_human","official_company_domain_unverified",7)
                            checks+=recover_one("requeue_corrected_intake_inputs",[])
                            both("INSERT INTO change_log(entity,entity_id,field,new_value,actor,reason,changed_at) VALUES('crm_customer_intake',?,'evidence_urls','fixture2','test','fixture',?)",(source_id,"2099-01-01 00:00:00"))
                            recovery_seed("auto_deferred","official_company_domain_unverified",7)
                            checks+=recover_one("requeue_late_enrichment_evidence",[cid])
                            both("DELETE FROM change_log WHERE entity='crm_customer_intake' AND entity_id=?",(source_id,))
                            korean_fixture_report=IR.REPORT_MARKER+"\n任务："+recovery_jid+"；完成时间：2026-11-12 09:18；研究状态：non_actionable_contact_only\n官网来源摘要（原文截取，非采购结论）：\n- https://synthetic-chemical.kr/： 코리아 화학 고품질 제품생산 MA BDO THF PTMEG 제58회 무역의 날\n联系人：新增待核验候选 0 个"
                            both("UPDATE customers SET domain='synthetic-chemical.kr',profile_md=? WHERE id=?",(korean_fixture_report,cid))
                            recovery_seed("done",None,8,{"official_evidence":2,"official_findings":[{"site":"synthetic-chemical.kr","company_type":"trader","product_matches":[],"application_keywords":[]}]})
                            checks+=recover_one("requeue_false_korean_trade_day_type_once",[cid])
                            both("UPDATE customers SET domain='fixture-recovery.example.invalid',country='Turkey' WHERE id=?",(cid,))
                            both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,last_error,next_attempt_at,updated_at) VALUES(?,'auto_deferred_no_contact','official_contact_missing_or_suppressed',?,?)",(cid,future,STAMP))
                            official={"official_evidence":5,"official_findings":[{"site":"https://fixture-recovery.example.invalid/en/about","product_matches":[],"application_keywords":[]}]}
                            recovery_seed("done",None,1,official)
                            checks+=recover_one("requeue_official_gateway_after_contact_gap",[cid])
                            recovery_seed("done",None,2,official)
                            checks+=recover_one("requeue_official_deep_navigation_after_gateway_gap",[cid])
                            recovery_seed("done",None,3,official)
                            checks+=recover_one("requeue_exhausted_official_gateway_discovery",[cid])
                            recovery_seed("done",None,4,official)
                            checks+=recover_one("requeue_automatic_contact_refresh",[cid])
                            with admin.transaction():
                                fields="stage,next_attempt_at,updated_at"
                                assert tuple(admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(cid,)).fetchone())==tuple(local.execute("SELECT "+fields+" FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,)).fetchone());checks+=1
                            both("INSERT INTO contacts(id,customer_id,email,source,verify_note,verify_result,is_do_not_send) VALUES('ir-recovery-json',?,'info@fixture-recovery.example.invalid','External Agent API:fixture','external_agent_unverified_needs_research','待核验',1)",(cid,))
                            recovery_seed("done",None,7,official)
                            checks+=recover_one("requeue_imported_mailbox_evidence",[cid])
                            recovery_seed("done",None,8,official)
                            checks+=recover_one("requeue_imported_mailbox_sitemap_recovery",[cid])
                            recovery_seed("done",None,9,official)
                            checks+=recover_one("requeue_locale_footer_contact_gap",[cid])
                            both("INSERT INTO change_log(entity,entity_id,field,new_value,actor,reason,changed_at) VALUES('crm_intake_research_jobs',?,'official_rendered_footer_recovery','fixture','test','fixture',?)",(recovery_jid,STAMP))
                            recovery_seed("done",None,9,{"imported_mailbox_attempts":[{"rendered_browser_errors":[{"error":"ValueError:official browser target has non-public DNS address"}]}]})
                            checks+=recover_one("requeue_fake_ip_render_recovery",[cid])
                            recovery_seed("done",None,10,{"imported_mailbox_attempts":[{"rendered_browser_errors":[{"error":"TimeoutError:isolated Chromium startup timeout"}]}]})
                            checks+=recover_one("requeue_browser_startup_timeout_recovery",[cid])
                            both("UPDATE crm_intake_trial_jobs SET stage='needs_human',last_error='company_category_not_established' WHERE customer_id=?",(cid,))
                            recovery_seed("done",None,10,official)
                            checks+=recover_one("requeue_official_sector_evidence_gap",[cid])
                            recovery_seed("done",None,10,official)
                            checks+=recover_one("requeue_official_sector_evidence_gap",[])
                            broken='{"status":"researched","evidence":"'+("x"*15000)
                            both("UPDATE crm_intake_research_jobs SET result_json=? WHERE id=?",(broken[:15000],recovery_jid))
                            checks+=recover_one("requeue_official_sector_evidence_gap",[])
                            checks+=recover_one("requeue_invalid_research_json",[cid])
                            both("UPDATE crm_intake_research_jobs SET status='done' WHERE id=?",(recovery_jid,))
                            checks+=recover_one("requeue_invalid_research_json",[])
                            both("DELETE FROM contacts WHERE id='ir-recovery-json'")
                            both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                            both("DELETE FROM change_log WHERE entity_id=?",(recovery_jid,))
                            # Final original cross-country recovery. The original
                            # resolver must see foreign first-party legal identity.
                            conflict_domain="synthetic-example.jp"
                            conflict_profile="Original retained notes\n\n"+IR.REPORT_MARKER+"\n任务："+recovery_jid+"；官网调查摘要：\n- https://synthetic-example.jp/：FAKE MB LTD 株式会社 東京都千代田区 会社概要 化粧品製造\n"
                            conflict_payload={"official_evidence":2,"official_findings":[{"site":conflict_domain,"company_type":None,"application_keywords":[],"product_matches":[],"pages_read":3}]}
                            both("UPDATE customers SET domain=?,profile_md=?,country='South Korea' WHERE id=?",(conflict_domain,conflict_profile,cid))
                            both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,last_error,next_attempt_at,updated_at) VALUES(?,'needs_human','company_category_not_established',?,?)",(cid,future,STAMP))
                            recovery_seed("done",None,2,conflict_payload)
                            def conflict_audit(actor):
                                both("INSERT INTO change_log(entity,entity_id,field,new_value,actor,reason,changed_at) VALUES('customers',?,'domain',?,?,'fixture original domain',?)",(cid,conflict_domain,actor,STAMP))
                            conflict_audit("web")
                            checks+=recover_one("requeue_wrong_country_official_domains",[])
                            conflict_audit("lanjing_intake_research_worker")
                            both("INSERT INTO contacts(id,customer_id,email,source) VALUES('ir-conflict-contact',?,'fake@synthetic-example.jp','External Agent API:fixture')",(cid,))
                            checks+=recover_one("requeue_wrong_country_official_domains",[])
                            both("DELETE FROM contacts WHERE id='ir-conflict-contact'")
                            both("INSERT INTO email_outbox(id,customer_id,to_addr,status) VALUES('ir-conflict-draft',?,'fixture@example.invalid','awaiting_approval')",(cid,))
                            checks+=recover_one("requeue_wrong_country_official_domains",[])
                            both("DELETE FROM email_outbox WHERE id='ir-conflict-draft'")
                            with patch.object(IRPort,"recovery_audit",side_effect=RuntimeError("fixture domain conflict audit rollback")):
                                try:
                                    with ir_pool.transaction() as c:
                                        fact_fence(c)
                                        IR.requeue_wrong_country_official_domains(c,repository=IRPort(c))
                                except RuntimeError as exc:assert str(exc)=="fixture domain conflict audit rollback";checks+=1
                                else:raise AssertionError("Domain correction without audit committed")
                            with admin.transaction():
                                assert tuple(admin.execute("SELECT domain,profile_md FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone())==(conflict_domain,conflict_profile);checks+=1
                                assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]=="done";checks+=1
                            checks+=recover_one("requeue_wrong_country_official_domains",[cid])
                            checks+=recover_one("requeue_wrong_country_official_domains",[])
                            with admin.transaction():
                                fields="domain,profile_md,country,excluded,status"
                                cr=admin.execute("SELECT "+fields+" FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()
                                assert tuple(cr)==tuple(local.execute("SELECT "+fields+" FROM customers WHERE id=?",(cid,)).fetchone());checks+=1
                                assert cr[0] is None and IR.INVALIDATED_COUNTRY_REPORT_MARKER in cr[1] and IR.REPORT_MARKER not in cr[1] and "東京都" in cr[1] and cr[2:]==("South Korea",1,"待背调");checks+=1
                                assert tuple(admin.execute("SELECT stage,last_error FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(cid,)).fetchone())==("auto_deferred_no_domain","company_category_not_established");checks+=1
                                assert admin.execute("SELECT attempts FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]==2;checks+=1
                                assert admin.execute("SELECT old_value FROM p3_prospect.change_log WHERE entity_id=%s AND field='domain' ORDER BY id DESC LIMIT 1",(cid,)).fetchone()[0]==conflict_domain;checks+=1
                            # Original shared queue priority, bounded waiting
                            # capacity, hard stops and original claim order.
                            import shared_business_evidence as IRSHARED
                            from postgres_intake_research_claim import startup_and_claim_isolated
                            both("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',last_error='insufficient_verified_business_category' WHERE customer_id=?",(cid,))
                            recovery_seed("needs_human","SSL EOF",3)
                            def shared_run(expected):
                                with ir_pool.transaction() as c:
                                    fact_fence(c)
                                    got=IRSHARED.queue_intake(c,now=STAMP,repository=IRPort(c))
                                want=IRSHARED.queue_intake(local,now=STAMP);local.commit()
                                assert got==want==expected,(got,want,expected)
                            with patch.dict(os.environ,{"CRM_SHARED_EVIDENCE_RECOVERY_V1":"0"}):
                                shared_run([]);checks+=1
                            with patch.dict(os.environ,{"CRM_SHARED_EVIDENCE_RECOVERY_V1":"1"}):
                                both("UPDATE customers SET stop_reason='fixture stop' WHERE id=?",(cid,))
                                shared_run([]);checks+=1
                                both("UPDATE customers SET stop_reason=NULL WHERE id=?",(cid,))
                                with patch.object(IRPort,"recovery_audit",side_effect=RuntimeError("fixture shared audit rollback")):
                                    try:
                                        with ir_pool.transaction() as c:
                                            fact_fence(c)
                                            IRSHARED.queue_intake(c,now=STAMP,repository=IRPort(c))
                                    except RuntimeError as exc:assert str(exc)=="fixture shared audit rollback";checks+=1
                                    else:raise AssertionError("Shared queue audit failure committed")
                                with admin.transaction():
                                    assert tuple(admin.execute("SELECT status,attempts,last_error FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone())==("needs_human",3,"SSL EOF");checks+=1
                                # Other synthetic jobs provide the existing waiting
                                # count, including retry and running rows.
                                for n in ("priority","retry","stale","exhausted","bad-date"):
                                    both("UPDATE crm_intake_research_jobs SET status='retry',last_error=?,due_at=? WHERE customer_id=?",(IRSHARED.QUEUED,future,"ir-claim-"+n))
                                both("UPDATE crm_intake_research_jobs SET status='running',last_error=?,updated_at=? WHERE customer_id='ir-claim-shared'",(IRSHARED.QUEUED,STAMP))
                                shared_run([]);checks+=1
                                both("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id='ir-claim-shared'")
                                shared_run([cid]);checks+=1
                                shared_run([]);checks+=1
                                with admin.transaction():
                                    assert tuple(admin.execute("SELECT status,attempts,last_error FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone())==("retry",3,IRSHARED.QUEUED);checks+=1
                                    pg_audit=admin.execute("SELECT field,actor,reason,evidence_json FROM p3_prospect.change_log WHERE entity_id=%s AND field='shared_business_recovery_queued'",(recovery_jid,)).fetchone()
                                    assert tuple(pg_audit)==tuple(local.execute("SELECT field,actor,reason,evidence_json FROM change_log WHERE entity_id=? AND field='shared_business_recovery_queued'",(recovery_jid,)).fetchone());checks+=1
                                # Complete original startup sweep then claim,
                                # with fixed explicit decision clock and no IO.
                                both("UPDATE crm_intake_research_jobs SET status='done' WHERE customer_id<>? AND customer_id LIKE ?",(cid,"ir-claim-%"))
                                pg_start=startup_and_claim_isolated(ir_pool,current=now)
                                stamp,created=IR._prepare_due(local,now)
                                sq_recovered={name:getattr(IR,name)(local,**({"current":now} if name in ("requeue_periodic_domain_refresh","requeue_automatic_contact_refresh") else {})) for name in STRATEGIES}
                                sq_shared=IRSHARED.queue_intake(local,now=stamp);local.commit()
                                found=IR._select_due(local,stamp)
                                sq_claim=IR._claim_due(local,found) if found else None;local.commit()
                                assert len(STRATEGIES)==31 and pg_start["recovered"]==sq_recovered and pg_start["shared"]==sq_shared and pg_start["enqueued"]==created;checks+=1
                                assert pg_start["action"]=="claimed" and pg_start["job"]["id"]==sq_claim["id"]==recovery_jid and pg_start["job"]["attempts"]==sq_claim["attempts"]==4;checks+=1
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                            both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                            both("DELETE FROM change_log WHERE entity_id=? OR entity_id=?",(recovery_jid,cid))
                            def check_shared_execution():
                                nonlocal checks
                                # Original shared fallback: real parser and trust
                                # registry, synthetic original HTML, never live IO.
                                from postgres_intake_research_result import run_shared_isolated
                                from lanjing_intake_dependency_recovery import business_evidence as ir_business
                                import lanjing_intake_progress_service as IRPROGRESS
                                shared_host="synthetic-film-polymer.com"
                                both("UPDATE customers SET name='Synthetic Film Polymer',domain=NULL,country='Turkey',tz='Europe/Istanbul',profile_md='Original retained notes' WHERE id=?",(cid,))
                                both("UPDATE crm_customer_intake SET evidence_json='[]' WHERE customer_id=?",(cid,))
                                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,last_error,next_attempt_at,attempts,updated_at) VALUES(?,'category_evidence_waiting','insufficient_verified_business_category',?,2,?)",(cid,future,STAMP))
                                for sid,typ,host in (("IR-SRC-A","association","association.example"),("IR-SRC-B","exhibition","expo.example")):
                                    both("INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,country,entry_url,is_enabled,is_public,source_only) VALUES(?,?,?,?,?,?,1,1,1)",(sid,sid,typ,"directory","Turkey","https://"+host+"/members"))
                                originals={u:"<html><h1>Synthetic Film Polymer</h1><p>Synthetic Film Polymer in Turkey. "+sentence+".</p><a href='https://"+shared_host+"/'>Company website</a></html>"
                                    for u,sentence in (("https://association.example/profile/synthetic","Manufactures plastic films"),("https://expo.example/exhibitors/synthetic","Produces polyethylene films for packaging"))}
                                resolver_result={"status":"unresolved","diagnostics":{}}
                                def local_collect(customer,pages):
                                    return IRSHARED.collect(local,customer,searcher=lambda *a,**k:[{"url":u,"title":"synthetic navigation hint"} for u in pages],fetcher=lambda u:pages[u],extra_urls=IR._shared_source_hints(local,recovery_jid,cid))
                                def shared_claim_fixture(domain=None,payload=None):
                                    both("UPDATE customers SET domain=? WHERE id=?",(domain,cid))
                                    both("DELETE FROM change_log WHERE entity_id=? OR entity_id=?",(cid,recovery_jid))
                                    both("UPDATE crm_intake_trial_jobs SET stage='category_evidence_waiting',next_attempt_at=? WHERE customer_id=?",(future,cid))
                                    recovery_seed("retry",IRSHARED.QUEUED,3,payload,due=STAMP)
                                    return parity_claim("claimed")
                                def shared_parity():
                                    with admin.transaction():
                                        for table,key,fields in (("customers","id","domain,country,tz,excluded,status,profile_md"),
                                            ("crm_intake_research_jobs","id","status,attempts,last_error,result_json,updated_at"),
                                            ("crm_intake_trial_jobs","customer_id","stage,next_attempt_at,attempts")):
                                            value=recovery_jid if key=="id" and table=="crm_intake_research_jobs" else cid
                                            assert tuple(admin.execute("SELECT "+fields+" FROM p3_prospect."+table+" WHERE "+key+"=%s",(value,)).fetchone())==tuple(local.execute("SELECT "+fields+" FROM "+table+" WHERE "+key+"=?",(value,)).fetchone()),table
                                        fields="entity,entity_id,field,old_value,new_value,actor,reason,evidence_json"
                                        actual=[tuple(x) for x in admin.execute("SELECT "+fields+" FROM p3_prospect.change_log WHERE actor=%s AND entity_id IN (%s,%s) ORDER BY id",(IRSHARED.ACTOR,cid,recovery_jid))]
                                        expected=[tuple(x) for x in local.execute("SELECT "+fields+" FROM change_log WHERE actor=? AND entity_id IN (?,?) ORDER BY id",(IRSHARED.ACTOR,cid,recovery_jid))]
                                        assert actual==expected,(actual,expected)
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone()
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                    return 6
                                with patch.dict(os.environ,{"CRM_SHARED_EVIDENCE_RECOVERY_V1":"1"}),patch.object(IRSHARED,"now_str",return_value=STAMP),open_runtime(postgres_root=root,postgres_role=IR_RESULT_ROLE,postgres_password=ir_result_password,postgres_schema_contract=contract,max_size=1) as shared_pool:
                                    shared_pg,shared_sq=shared_claim_fixture()
                                    # Fault on the final audit rolls back adoption,
                                    # proof and job/trial updates, not prior resolver.
                                    audit_method=IRResultPort.audit_row
                                    def fail_finish(self,record):
                                        if record["field"]=="shared_business_recovery_finished":raise RuntimeError("fixture shared finish rollback")
                                        return audit_method(self,record)
                                    with patch.object(IRResultPort,"audit_row",fail_finish):
                                        try:run_shared_isolated(shared_pool,shared_pg,current=now,fixture_profiles=originals,fixture_resolution=resolver_result)
                                        except RuntimeError as exc:assert str(exc)=="fixture shared finish rollback";checks+=1
                                        else:raise AssertionError("Partial shared write committed")
                                    with admin.transaction():
                                        assert admin.execute("SELECT domain FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()[0] is None;checks+=1
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.change_log WHERE entity_id=%s AND actor=%s",(cid,IRSHARED.ACTOR)).fetchone();checks+=1
                                        assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]=="running";checks+=1
                                    # Fresh synthetic claim for positive parity.
                                    shared_pg,shared_sq=shared_claim_fixture()
                                    got=run_shared_isolated(shared_pool,shared_pg,current=now,fixture_profiles=originals,fixture_resolution=resolver_result)
                                    sc=IR._valid_customer(local,cid)
                                    res=IR.resolve_missing_domain(local,sc,resolver=lambda *a,**k:deepcopy(resolver_result))
                                    IR._persist_domain_resolution(local,recovery_jid,res);local.commit()
                                    ext=local_collect(sc,originals)
                                    want=IR._save_shared_fallback(local,shared_sq,sc,ext,"domain_unverified",0,adopt=True)
                                    assert got==want and got["action"]=="independent_business_ready",(got,want);checks+=1
                                    checks+=shared_parity()
                                    with shared_pool.transaction(read_only=True) as c:
                                        sp=IRResultPort(c);current_customer=dict(sp.customer(cid))
                                        proof=IRSHARED.stored(c,current_customer,repository=sp)
                                        assert proof["ready"] and proof["categories"]==["plastic_processing"] and proof["publisher_count"]==2;checks+=1
                                        assert not proof["purchase_proven"] and not proof["contact_proven"];checks+=1
                                        assert IRPROGRESS.project(c,cid,repository=sp)["business_evidence_basis"]=="independent_original_profiles";checks+=1
                                        cache=IRSHARED.collect(c,current_customer,repository=sp,searcher=lambda *a,**k:(_ for _ in ()).throw(AssertionError("cached search")),fetcher=lambda u:(_ for _ in ()).throw(AssertionError("cached fetch")))
                                        assert cache["search_calls"]==cache["fetch_calls"]==0 and cache["reused_source_count"]==2;checks+=1
                                    try:run_shared_isolated(shared_pool,shared_pg,current=now,fixture_profiles=originals,fixture_resolution=resolver_result)
                                    except RuntimeError as exc:assert "superseded" in str(exc);checks+=1
                                    else:raise AssertionError("Shared duplicate settlement allowed")
                                    both("UPDATE discovery_source_registry SET is_enabled=0 WHERE id='IR-SRC-B'")
                                    with shared_pool.transaction(read_only=True) as c:
                                        sp=IRResultPort(c)
                                        assert not IRSHARED.stored(c,dict(sp.customer(cid)),repository=sp)["ready"];checks+=1
                                    both("UPDATE discovery_source_registry SET is_enabled=1 WHERE id='IR-SRC-B'")
                                    # Known-domain failure, single/syndicated source
                                    # cannot count as independent corroboration.
                                    failed={"website":"https://"+shared_host,"contact_research_status":"no_contact_found","pages":[],"contacts":[],"errors":[{"error":"TLS EOF"}]}
                                    for pages in (dict(list(originals.items())[:1]),{u:next(iter(originals.values())) for u in originals}):
                                        shared_pg,shared_sq=shared_claim_fixture(shared_host)
                                        got=run_shared_isolated(shared_pool,shared_pg,current=now,fixture_profiles=pages,fixture_official={shared_host:failed})
                                        sc=IR._valid_customer(local,cid)
                                        sq_research=CRS.research_customer_contacts(local,cid,research_fn=lambda *a:deepcopy(failed),allow_official_referral=True,allow_intake_hold=True,shared_transport_recovery=True)
                                        local.commit()
                                        ext=local_collect(sc,pages)
                                        want=IR._save_shared_fallback(local,shared_sq,sc,ext,IR._official_failure_reason(sq_research),0)
                                        assert got==want and got["action"]=="business_evidence_review",(got,want);checks+=1
                                        checks+=shared_parity()
                                    # Existing first-party evidence remains distinct
                                    # and survives a failed official recrawl.
                                    prior={"official_evidence":1,"official_findings":[{"site":shared_host,"company_type":"compounder","application_keywords":["polymer compounding"]}]}
                                    shared_pg,shared_sq=shared_claim_fixture(shared_host,prior)
                                    got=run_shared_isolated(shared_pool,shared_pg,current=now,fixture_profiles={},fixture_official={shared_host:failed})
                                    sc=IR._valid_customer(local,cid)
                                    sq_research=CRS.research_customer_contacts(local,cid,research_fn=lambda *a:deepcopy(failed),allow_official_referral=True,allow_intake_hold=True,shared_transport_recovery=True)
                                    local.commit()
                                    want=IR._save_shared_fallback(local,shared_sq,sc,local_collect(sc,{}),IR._official_failure_reason(sq_research),0)
                                    assert got==want and got["action"]=="reused_official_evidence_ready",(got,want);checks+=1
                                    checks+=shared_parity()
                                    # Original official success must not overwrite
                                    # its first-party proof with independent sources.
                                    shared_pg,shared_sq=shared_claim_fixture(shared_host)
                                    good_official={"website":"https://"+shared_host,"contact_research_status":"no_contact_found","company_type":"compounder","application_keywords":["polymer compounding"],"pages":[{"url":"https://"+shared_host+"/about","text":"Synthetic Film Polymer manufactures engineering plastic compounds.","links":[]}],"contacts":[],"matches":[],"errors":[]}
                                    got=run_shared_isolated(shared_pool,shared_pg,current=now,fixture_profiles={},fixture_official={shared_host:good_official})
                                    sc=IR._valid_customer(local,cid)
                                    sq_research=CRS.research_customer_contacts(local,cid,research_fn=lambda *a:deepcopy(good_official),allow_official_referral=True,allow_intake_hold=True,shared_transport_recovery=True)
                                    IR._persist_official_result(local,shared_sq,sc,sq_research,[],current=now);local.commit()
                                    ready=ir_business(local,cid)["ready"]
                                    if not ready:
                                        IRSHARED.record(local,sc,local_collect(sc,{}))
                                        ready=ir_business(local,cid)["ready"]
                                    IRSHARED.finish(local,shared_sq,sc,ready=ready,reason="official_or_independent_ready" if ready else "business_category_evidence_incomplete",official=True);local.commit()
                                    assert got["action"]=="researched" and got["official_evidence"]>0;checks+=1
                                    checks+=shared_parity()
                                    # Persistent private phase receipts, exact original
                                    # claim and source context; no real transport.
                                    from postgres_intake_research_receipt import ReceiptStore,startup_with_receipts_isolated
                                    from pathlib import Path
                                    journal=ReceiptStore(shared_pool)
                                    shared_pg,shared_sq=shared_claim_fixture()
                                    identity_key=journal.reserve(shared_pg,"identity",current=now,shared=True)
                                    assert journal.replay()[identity_key]["action"]=="outcome_unknown";checks+=1
                                    assert startup_with_receipts_isolated(ir_pool,shared_pool,current=now+timedelta(hours=2))["action"]=="receipt_review";checks+=1
                                    try:journal.reserve(shared_pg,"identity",current=now,shared=True)
                                    except PendingMigration:checks+=1
                                    else:raise AssertionError("Unknown outcome re-executed")
                                    with admin.transaction():
                                        assert admin.execute("SELECT 1 FROM p3_prospect.change_log WHERE entity_id=%s AND field='domain_resolution_started'",(recovery_jid,)).fetchone();checks+=1
                                    journal.record(identity_key,resolver_result)
                                    try:journal.record(identity_key,{"status":"different"})
                                    except PendingMigration:checks+=1
                                    else:raise AssertionError("Conflicting receipt overwritten")
                                    with patch.object(IRResultPort,"audit_row",side_effect=RuntimeError("fixture checkpoint rollback")):
                                        try:journal.settle(identity_key)
                                        except RuntimeError as exc:assert str(exc)=="fixture checkpoint rollback";checks+=1
                                        else:raise AssertionError("Failed checkpoint committed")
                                    assert (journal.root/(identity_key+".json")).is_file();checks+=1
                                    identity_done=ReceiptStore(shared_pool).replay()[identity_key]
                                    assert identity_done["action"]=="shared_pending";checks+=1
                                    assert startup_with_receipts_isolated(ir_pool,shared_pool,current=now+timedelta(hours=2))["action"]=="receipt_continuation_required";checks+=1
                                    assert not (journal.root/(identity_key+".json")).exists();checks+=1
                                    with admin.transaction():
                                        assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id=%s AND field='isolated_phase_receipt'",(recovery_jid,)).fetchone()[0]==1;checks+=1
                                    final_key=journal.reserve(shared_pg,"shared",current=now,shared=True,previous=identity_key)
                                    journal.record(final_key,originals)
                                    receipt_path=journal.root/(final_key+".json")
                                    # Simulate a crash after DB commit and before
                                    # removing its journal; reopen store and reconcile.
                                    original_unlink=Path.unlink
                                    def interrupted_unlink(path,*args,**kwargs):
                                        if path==receipt_path:raise OSError("fixture interruption after commit")
                                        return original_unlink(path,*args,**kwargs)
                                    with patch.object(Path,"unlink",interrupted_unlink):
                                        try:journal.settle(final_key)
                                        except OSError as exc:assert str(exc)=="fixture interruption after commit";checks+=1
                                        else:raise AssertionError("Interruption not exercised")
                                    assert receipt_path.exists();checks+=1
                                    with patch.object(IRSHARED,"collect",side_effect=AssertionError("Completed response must not recollect")):
                                        replayed=ReceiptStore(shared_pool).replay()[final_key]
                                    assert replayed["action"]=="independent_business_ready";checks+=1
                                    assert not receipt_path.exists();checks+=1
                                    with admin.transaction():
                                        assert tuple(admin.execute("SELECT domain,excluded FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone())==(shared_host,1);checks+=1
                                        assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id=%s AND field='isolated_phase_receipt'",(recovery_jid,)).fetchone()[0]==2;checks+=1
                                        assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id=%s AND field='shared_business_recovery_finished'",(recovery_jid,)).fetchone()[0]==1;checks+=1
                                    # Known-domain official success, then resume
                                    # independently committed shared finish.
                                    shared_pg,shared_sq=shared_claim_fixture(shared_host)
                                    official_key=journal.reserve(shared_pg,"official",current=now,shared=True)
                                    journal.record(official_key,{shared_host:good_official})
                                    official_done=journal.settle(official_key)
                                    assert official_done["action"]=="researched";checks+=1
                                    final_key=journal.reserve(shared_pg,"shared",current=now,shared=True,previous=official_key)
                                    journal.record(final_key,{})
                                    with patch.object(CRS,"research_customer_contacts",side_effect=AssertionError("Official phase must not rerun")):
                                        finished=ReceiptStore(shared_pool).settle(final_key)
                                    assert finished["action"]=="researched";checks+=1
                                    with admin.transaction():
                                        assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id=%s AND field='shared_business_recovery_finished'",(recovery_jid,)).fetchone()[0]==1;checks+=1
                                    # Changed source evidence at the same timestamp
                                    # rejects stale receipt without overwriting it.
                                    shared_pg,shared_sq=shared_claim_fixture()
                                    late_key=journal.reserve(shared_pg,"identity",current=now,shared=True)
                                    journal.record(late_key,resolver_result)
                                    both("UPDATE crm_customer_intake SET evidence_json=? WHERE customer_id=?",(json.dumps(["https://fresh.example/profile/new"]),cid))
                                    try:journal.settle(late_key)
                                    except PendingMigration as exc:assert "inputs changed" in str(exc);checks+=1
                                    else:raise AssertionError("Stale receipt overwritten newer evidence")
                                    assert (journal.root/(late_key+".json")).exists();checks+=1
                                    with admin.transaction():
                                        assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]=="running";checks+=1
                                        assert admin.execute("SELECT evidence_json FROM p3_prospect.crm_customer_intake WHERE customer_id=%s",(cid,)).fetchone()[0]==json.dumps(["https://fresh.example/profile/new"]);checks+=1
                                    # Corrupt receipt blocks replay, never runs transport.
                                    (journal.root/(late_key+".json")).write_text('{"data":{},"sha256":"bad"}')
                                    try:journal.replay()
                                    except ValueError:checks+=1
                                    else:raise AssertionError("Corrupt receipt accepted")
                                    # Explicit synthetic test cleanup only. Real recovery
                                    # must preserve unresolved receipts for review.
                                    (journal.root/(late_key+".json")).unlink()
                                    both("UPDATE crm_customer_intake SET evidence_json='[]' WHERE customer_id=?",(cid,))
                                    # Actual original request plans and automatic
                                    # continuation from committed phases.
                                    from postgres_intake_research_receipt import execute_claim_isolated,original_request
                                    shared_pg,shared_sq=shared_claim_fixture()
                                    partial=execute_claim_isolated(shared_pool,shared_pg,current=now,fixtures={"identity":resolver_result})
                                    assert partial["action"]=="fixture_required" and partial["phase"]=="shared" and partial["executed"]==["identity"];checks+=1
                                    resumed=startup_with_receipts_isolated(ir_pool,shared_pool,current=now+timedelta(hours=2),fixture_responses={recovery_jid:{"shared":originals}})
                                    assert resumed["action"]=="independent_business_ready" and resumed["executed"]==["shared"] and resumed["reused"]==["identity"];checks+=1
                                    with admin.transaction():
                                        assert admin.execute("SELECT attempts FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]==4;checks+=1
                                    shared_pg,shared_sq=shared_claim_fixture()
                                    verified={"status":"verified","resolution":{"domain":shared_host,"confidence":"high","evidence":{"homepage_match":True,"website_pages_checked":1,"office_geo":{"source_url":"https://"+shared_host+"/","country":"Turkey","tz":"Europe/Istanbul","evidence_kind":"verified_first_party_office_address","excerpt":"Synthetic office address"}}},"diagnostics":{"search_calls":1}}
                                    partial=execute_claim_isolated(shared_pool,shared_pg,current=now,fixtures={"identity":verified})
                                    assert partial["action"]=="fixture_required" and partial["phase"]=="official";checks+=1
                                    got=execute_claim_isolated(shared_pool,shared_pg,current=now,fixtures={"official":{shared_host:good_official},"shared":{}})
                                    assert got["action"]=="researched" and got["executed"]==["official","shared"] and got["reused"]==["identity"];checks+=1
                                    with admin.transaction():
                                        assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id=%s AND field='isolated_phase_receipt'",(recovery_jid,)).fetchone()[0]==3;checks+=1
                                        assert admin.execute("SELECT attempts FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]==4;checks+=1
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                    # Original resolver strategy dispatch with real
                                    # card context and original search options.
                                    def route_claim(marker,domain=None,country="Turkey"):
                                        both("UPDATE customers SET domain=?,country=? WHERE id=?",(domain,country,cid))
                                        both("DELETE FROM change_log WHERE entity_id=? OR entity_id=?",(cid,recovery_jid))
                                        recovery_seed("retry",marker,3,due=STAMP)
                                        return parity_claim("claimed")[0]
                                    for marker in ("intake_domain_alias_retry","intake_domain_periodic_retry","intake_korean_local_registry_retry","intake_short_name_deep_site_retry","intake_country_tld_prior_retry"):
                                        route=route_claim(marker)
                                        with shared_pool.transaction(read_only=True) as c:
                                            plan=original_request(IRResultPort(c),route,"identity",False)
                                            assert plan["options"]["search_queries"]==IR._alternate_official_domain_queries("Synthetic Film Polymer","Turkey") and plan["options"]["site_check_cap"]==3;checks+=1
                                    both("UPDATE crm_customer_intake SET notes='Business card 名片. 候选联系人：P3；姓名：S.J.LEE / fixture；岗位：Manager；masterbatch' WHERE customer_id=?",(cid,))
                                    route=route_claim("intake_korean_card_context_retry",country="South Korea")
                                    with shared_pool.transaction(read_only=True) as c:
                                        plan=original_request(IRResultPort(c),route,"identity",False)
                                        assert plan["options"]["search_queries"]==IR._korean_card_context_queries(local,cid,"Synthetic Film Polymer") and "S.J.LEE" in plan["options"]["search_queries"][0];checks+=1
                                    route=route_claim("v3_intake_country_recheck",domain=shared_host,country=None)
                                    with shared_pool.transaction(read_only=True) as c:
                                        plan=original_request(IRResultPort(c),route,"identity",False)
                                        assert plan["options"]=={"country":"","search_queries":[],"site_check_cap":1} and plan["identity"]["evidence_urls"]==["https://"+shared_host+"/"];checks+=1
                                    both("INSERT INTO contacts(id,customer_id,email,source) VALUES('ir-route-card',?,'buyer@synthetic-film-polymer.com','Customer Intake business card:fixture')",(cid,))
                                    route=route_claim("intake_domain_alias_retry")
                                    with shared_pool.transaction(read_only=True) as c:
                                        plan=original_request(IRResultPort(c),route,"identity",False)
                                        assert plan["identity"]["card_email_domain_candidate_url"]=="https://"+shared_host+"/" and plan["options"]["search_queries"][-1]=='site:'+shared_host+' "Synthetic Film Polymer"';checks+=1
                                    both("DELETE FROM contacts WHERE id='ir-route-card'")
                                    # Original official flags and original new
                                    # first-party page hints, not new strategies.
                                    for marker in ("intake_gateway_sitemap_retry","official_rendered_footer_retry","official_fakeip_doh_retry","official_chromium_coldstart_retry","fresh_external_source_evidence","invalid_research_json_retry","periodic_official_contact_refresh"):
                                        route=route_claim(marker,domain=shared_host)
                                        with shared_pool.transaction(read_only=True) as c:
                                            plan=original_request(IRResultPort(c),route,"official",False)
                                            assert plan["sites"]==[shared_host] and plan["deep_official_channel_recovery"]==(marker=="intake_gateway_sitemap_retry") and plan["rendered_official_recovery"]==(marker in ("official_rendered_footer_retry","official_fakeip_doh_retry","official_chromium_coldstart_retry"));checks+=1
                                        result=execute_claim_isolated(shared_pool,route,current=now,fixtures={"official":{shared_host:good_official}})
                                        assert result["action"]=="researched" and result["executed"]==["official"];checks+=1
                                    route=route_claim("fresh_external_source_evidence",domain=shared_host)
                                    both("UPDATE crm_customer_intake SET evidence_json=? WHERE customer_id=?",(json.dumps(["https://"+shared_host+"/contact","https://other.example/contact"]),cid))
                                    key=journal.reserve(route,"official",current=now)
                                    plan=journal.request(key)
                                    assert plan["sites"]==["https://"+shared_host+"/contact",shared_host] and plan["crawler_options"]["exact_official_hint"];checks+=1
                                    journal.record(key,{"https://"+shared_host+"/contact":good_official,shared_host:good_official})
                                    assert journal.settle(key)["action"]=="researched";checks+=1
                                    both("UPDATE crm_customer_intake SET evidence_json='[]' WHERE customer_id=?",(cid,))
                                    # Original resolver/crawler/HTML and shared
                                    # transport algorithms, not fabricated results.
                                    from postgres_intake_research_transport import KEY
                                    import prospect_public_source_crawler as PSC
                                    import prospect_source_identity_resolver as RES
                                    import prospect_website_research as WEB
                                    import shared_business_transport as ST
                                    import socket
                                    def raw_transport(**channels):return {KEY:channels}
                                    root_url="https://"+shared_host+"/"
                                    homepage="<html><body><h1>Synthetic Film Polymer</h1><p>We manufacture polyethylene films for packaging. Office address: Istanbul, Turkey.</p></body></html>"
                                    def reject_live(*a,**kw):raise AssertionError("Real external transport forbidden")
                                    def check_raw_transport():
                                        nonlocal checks
                                        with patch.object(socket,"getaddrinfo",side_effect=reject_live) as dns,patch.object(WEB,"_default_fetch",side_effect=reject_live) as live,patch.object(ST,"fetch",side_effect=reject_live) as pinned,patch.object(WEB,"_render_official_page_in_ephemeral_browser",side_effect=reject_live) as browser,patch.object(RES.PWS,"search",side_effect=reject_live) as search:
                                            claim=route_claim("intake_domain_alias_retry")
                                            with shared_pool.transaction(read_only=True) as c:
                                                request=original_request(IRResultPort(c),claim,"identity",False)
                                            hits=[{"url":root_url,"title":"Synthetic Film Polymer - Official Website","description":"Synthetic Film Polymer manufactures plastic films in Turkey."},{"url":"https://indiamart.com/synthetic-film-polymer","title":"Synthetic Film Polymer directory"}]
                                            queries=request["options"]["search_queries"]
                                            inputs=raw_transport(search={q:hits for q in queries},html={root_url:homepage})
                                            outcome=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"identity":inputs,"official":raw_transport(html={root_url:homepage})})
                                            assert outcome["action"]=="researched" and outcome["executed"]==["identity","official"],outcome;checks+=1
                                            with admin.transaction():
                                                assert admin.execute("SELECT domain FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()[0]==shared_host;checks+=1
                                                payload=json.loads(admin.execute("SELECT result_json FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0])
                                                assert payload["domain_resolution_attempts"][0]["search_calls"] in range(1,len(queries)+1);checks+=1
                                            claim=route_claim("v3_intake_country_recheck",domain=shared_host,country=None)
                                            outcome=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"identity":raw_transport(html={root_url:homepage})})
                                            assert outcome["action"]=="country_verified",outcome;checks+=1
                                            with admin.transaction():
                                                assert admin.execute("SELECT country FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()[0]=="土耳其";checks+=1
                                            # Deep supplement follows genuine sitemap,
                                            # then creates only a pending contact.
                                            claim=route_claim("intake_gateway_sitemap_retry",domain=shared_host)
                                            address="info@"+shared_host
                                            sitemap="<urlset><url><loc>"+root_url+"contact.html</loc></url></urlset>"
                                            docs={root_url:homepage,root_url+"robots.txt":"Sitemap: "+root_url+"sitemap.xml",root_url+"sitemap.xml":sitemap,root_url+"contact.html":"<html><body>Contact Synthetic Film Polymer: "+address+"</body></html>"}
                                            outcome=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"official":raw_transport(html=docs)})
                                            assert outcome["action"]=="researched" and outcome["created_contacts"]==1,outcome;checks+=1
                                            with admin.transaction():
                                                contact=admin.execute("SELECT email,verify_result FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                                assert tuple(contact)==(address,"待核验");checks+=1
                                            both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                                            # Original localized footer recovery:
                                            # imported hint alone is never proof.
                                            claim=route_claim("official_rendered_footer_retry",domain=shared_host)
                                            article=root_url+"en/company/about-us.html"
                                            locale=root_url+"en/"
                                            both("UPDATE crm_customer_intake SET official_contact_url=? WHERE customer_id=?",(article,cid))
                                            both("INSERT INTO contacts(id,customer_id,email,source,verify_note,verify_result,is_do_not_send) VALUES('ir-render-fixture',?,'info@synthetic-film-polymer.com','External Agent API:fixture','external_agent_unverified_needs_research','待核验',1)",(cid,))
                                            docs={article:homepage,root_url:homepage,locale:"<html><body><div id='footer'></div><script>renderFooterIntoDOM()</script></body></html>",root_url+"robots.txt":"User-agent: *\nDisallow: /"}
                                            outcome=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"official":raw_transport(html=docs,rendered_html={locale:"<html><body><footer>Contact: "+address+"</footer></body></html>"})})
                                            assert outcome["action"]=="researched",outcome;checks+=1
                                            with admin.transaction():
                                                row=admin.execute("SELECT source,verify_result,is_do_not_send FROM p3_prospect.contacts WHERE id='ir-render-fixture'").fetchone()
                                                assert row[0].startswith("Agent官网研究") and tuple(row[1:])==("待核验",1),tuple(row);checks+=1
                                            both("DELETE FROM contacts WHERE id='ir-render-fixture'")
                                            both("UPDATE crm_customer_intake SET official_contact_url=NULL WHERE customer_id=?",(cid,))
                                            # Raw standard transport failure -> original pinned fallback.
                                            claim=route_claim("periodic_official_contact_refresh",domain=shared_host)
                                            outcome=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"official":raw_transport(html={root_url:{"error":"TLS EOF"}},recovery_html={root_url:homepage})})
                                            assert outcome["action"]=="researched",outcome;checks+=1
                                            # Explicit missing response must not be
                                            # counted as a normal crawler failure.
                                            claim=route_claim("intake_gateway_sitemap_retry",domain=shared_host)
                                            broken_key=journal.reserve(claim,"official",current=now)
                                            journal.record(broken_key,raw_transport(html={root_url:homepage}))
                                            try:journal.settle(broken_key)
                                            except ValueError as exc:assert "Incomplete explicit synthetic transport" in str(exc);checks+=1
                                            else:raise AssertionError("Missing transport accepted")
                                            with admin.transaction():
                                                assert admin.execute("SELECT status FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone()[0]=="running";checks+=1
                                            (journal.root/(broken_key+".json")).unlink()
                                            # Original shared search receives actual
                                            # explicit result rows, not fabricated hints.
                                            claim,_=shared_claim_fixture()
                                            with shared_pool.transaction(read_only=True) as c:
                                                request=original_request(IRResultPort(c),claim,"identity",True)
                                            from postgres_intake_research_receipt import original_request as project_request
                                            phase=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"identity":raw_transport(search={q:[] for q in ["Synthetic Film Polymer Turkey","Synthetic Film Polymer official website"]})})
                                            assert phase["action"]=="fixture_required" and phase["phase"]=="shared",phase;checks+=1
                                            with shared_pool.transaction(read_only=True) as c:
                                                plan=project_request(IRResultPort(c),claim,"shared",True)
                                            rows=[{"url":url,"title":"Synthetic Film Polymer"} for url in originals]
                                            outcome=execute_claim_isolated(shared_pool,claim,current=now,fixtures={"shared":raw_transport(search={q:rows for q in plan["search_queries"]},html=originals)})
                                            assert outcome["action"]=="independent_business_ready",outcome;checks+=1
                                            assert dns.call_count==live.call_count==pinned.call_count==browser.call_count==search.call_count==0;checks+=1
                                    check_raw_transport()
                                    # Original released-card eligibility, SQL parity only.
                                    both("DELETE FROM change_log WHERE entity_id=? OR entity_id=?",(cid,recovery_jid))
                                    both("UPDATE customers SET domain=NULL,country='South Korea',tz='Asia/Seoul',excluded=0,status='待开发',exclude_reason=NULL,profile_md='Released card original notes' WHERE id=?",(cid,))
                                    recovery_seed("retry",None,2,due=STAMP)
                                    parity_claim("cancelled");checks+=1
                                    both("INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) VALUES('crm_intake_trial_jobs',?,'card_independent_website_recovery','auto_deferred_no_domain','card_first_touch_pending','lanjing_intake_trial_worker','fixture original release',?)",(cid,STAMP))
                                    recovery_seed("retry",None,2,due=STAMP)
                                    released_pg,released_sq=parity_claim("claimed")
                                    released_fixture={"status":"verified","resolution":{"domain":shared_host,"confidence":"high","evidence":{"homepage_match":True,"website_pages_checked":2}},"diagnostics":{"candidate_checks":[]}}
                                    released_result=settle_identity_isolated(shared_pool,released_pg,current=now,fixture_resolution=released_fixture)
                                    sc=IR._valid_customer(local,cid)
                                    released_sqlite=IR.resolve_missing_domain(local,sc,resolver=lambda *a,**kw:deepcopy(released_fixture))
                                    history=IR._persist_domain_resolution(local,recovery_jid,released_sqlite);local.commit()
                                    assert released_result["action"]=="domain_verified" and released_sqlite["ok"] and released_result["job"]["domain_resolution_history"]==history;checks+=1
                                    released_crawl=WEB.research_website(shared_host,[],fetcher=lambda u:"<html><body>Synthetic Film Polymer manufactures plastic film. Contact info@"+shared_host+"</body></html>")
                                    got=settle_official_isolated(shared_pool,released_result["job"],current=now,fixture_pages={shared_host:released_crawl})
                                    sq_result=CRS.research_customer_contacts(local,cid,research_fn=lambda *a:deepcopy(released_crawl),allow_official_referral=True,allow_intake_hold=True)
                                    IR._persist_official_result(local,released_sq,IR._valid_customer(local,cid),sq_result,history,current=now);local.commit()
                                    assert got["action"]=="researched" and got["created_contacts"]==sq_result["created_count"]==1;checks+=1
                                    with admin.transaction():
                                        fields="domain,country,tz,excluded,status,profile_md"
                                        row=admin.execute("SELECT "+fields+" FROM p3_prospect.customers WHERE id=%s",(cid,)).fetchone()
                                        assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM customers WHERE id=?",(cid,)).fetchone())==(shared_host,"South Korea","Asia/Seoul",0,"待开发","Released card original notes");checks+=1
                                        fields="status,attempts,last_error,result_json"
                                        assert tuple(admin.execute("SELECT "+fields+" FROM p3_prospect.crm_intake_research_jobs WHERE id=%s",(recovery_jid,)).fetchone())==tuple(local.execute("SELECT "+fields+" FROM crm_intake_research_jobs WHERE id=?",(recovery_jid,)).fetchone());checks+=1
                                        fields="email,source,verify_result,is_do_not_send,verified_at,email_mx"
                                        row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE customer_id=%s",(cid,)).fetchone()
                                        assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE customer_id=?",(cid,)).fetchone()) and tuple(row[2:])==("待核验",0,None,None);checks+=1
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                    both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                                    def check_original_history():
                                        nonlocal checks
                                        import sqlite3
                                        import customer_knowledge_projection as KP
                                        import customer_knowledge_service as KNOWLEDGE
                                        import emailcheck
                                        from postgres_recovery_history import IsolatedKnowledge
                                        from lanjing_legacy_card_contact_sync import PREFIX,HOLD
                                        historical_path=root/"fixture_knowledge.sqlite"
                                        addr="info@"+shared_host
                                        ct="ir-historical-positive"
                                        with closing(sqlite3.connect(historical_path)) as archive:
                                            archive.executescript(KP.SCHEMA)
                                            archive.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) VALUES('KID:CUS-99996','CUS-99996','Fixture Intake','fixtureintake',?)",(shared_host,))
                                            archive.commit()
                                        knowledge=IsolatedKnowledge(historical_path,root=root)
                                        both("INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id,shared_identity_id,verified_by,linked_at) VALUES(?,'CUS-99996','KID:CUS-99996','fixture',?)",(cid,STAMP))
                                        both("INSERT INTO contacts(id,customer_id,email,source,verify_note,verify_result,is_do_not_send,notes) VALUES(?,?,?,?,?,'待核验',1,'original notes')",(ct,cid,addr,PREFIX+"fixture",HOLD))
                                        passed={"result":"通过","mx_status":"ok"}
                                        failed={"result":"无MX","mx_status":"missing"}
                                        def reset(dnc=1):
                                            both("DELETE FROM change_log WHERE entity='contacts' AND entity_id=?",(ct,))
                                            both("UPDATE contacts SET verify_note=?,verify_result='待核验',is_do_not_send=?,email_mx=NULL,verified_at=NULL,notes='original notes' WHERE id=?",(HOLD,dnc,ct))
                                        def one(response,expected,expected_calls,dnc=1):
                                            nonlocal checks
                                            with patch.object(CRS,"now_str",return_value=STAMP),patch.object(KNOWLEDGE,"TARGET_FILE",historical_path),patch.object(emailcheck,"check",side_effect=AssertionError("No live MX")),patch.object(IRResultPort,"historical_mx",autospec=True,return_value=response) as pg_mx:
                                                with shared_pool.transaction() as c:
                                                    fact_fence(c)
                                                    port=IRResultPort(c,knowledge=knowledge,fixture_mx={addr:response})
                                                    got=CRS._refresh_archived_contact_from_official_evidence(c,dict(port.customer(cid)),dict(port.contact(ct,cid)),email=addr,source_url=root_url,candidate={},repository=port)
                                                from unittest.mock import Mock
                                                sq_mx=Mock(return_value=response)
                                                want=CRS._refresh_archived_contact_from_official_evidence(local,IR._valid_customer(local,cid),dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone()),email=addr,source_url=root_url,candidate={},verifier=sq_mx)
                                                local.commit()
                                                assert got==want and got["promoted"]==expected,(got,want);checks+=1
                                                assert pg_mx.call_count==sq_mx.call_count==expected_calls;checks+=1
                                            with admin.transaction():
                                                fields="source,verify_note,verify_result,is_do_not_send,email_mx,verified_at,notes"
                                                row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE id=%s",(ct,)).fetchone()
                                                assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE id=?",(ct,)).fetchone());checks+=1
                                                assert tuple(row[2:6])==(("通过",0,1,STAMP) if expected else ("待核验",dnc,None,None));checks+=1
                                                fields="field,old_value,new_value,actor,reason"
                                                assert [tuple(r) for r in admin.execute("SELECT "+fields+" FROM p3_prospect.change_log WHERE entity='contacts' AND entity_id=%s ORDER BY id",(ct,))]==[tuple(r) for r in local.execute("SELECT "+fields+" FROM change_log WHERE entity='contacts' AND entity_id=? ORDER BY id",(ct,))];checks+=1
                                        one(failed,False,1)
                                        both("INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) VALUES('contacts',?,'is_do_not_send','0','1','web','manual restriction',?)",(ct,STAMP))
                                        one(passed,False,0)
                                        reset()
                                        with closing(sqlite3.connect(historical_path)) as archive:
                                            archive.execute("INSERT INTO contact_restrictions(restriction_id,customer_identity_id,channel,address,category,severity,evidence_ref) VALUES('fixture-hard','KID:CUS-99996','email',?,'bounce','hard_block','fixture-ref')",(addr,))
                                            archive.commit()
                                        one(passed,False,0)
                                        with closing(sqlite3.connect(historical_path)) as archive:
                                            archive.execute("DELETE FROM contact_restrictions WHERE restriction_id='fixture-hard'")
                                            archive.commit()
                                        with patch.object(IRResultPort,"audit_row",side_effect=RuntimeError("fixture historical audit rollback")):
                                            try:
                                                with shared_pool.transaction() as c:
                                                    fact_fence(c)
                                                    port=IRResultPort(c,knowledge=knowledge,fixture_mx={addr:passed})
                                                    CRS._refresh_archived_contact_from_official_evidence(c,dict(port.customer(cid)),dict(port.contact(ct,cid)),email=addr,source_url=root_url,candidate={},repository=port)
                                            except RuntimeError as exc:assert str(exc)=="fixture historical audit rollback";checks+=1
                                            else:raise AssertionError("Historical verification without audit committed")
                                        with admin.transaction():
                                            assert tuple(admin.execute("SELECT verify_result,is_do_not_send FROM p3_prospect.contacts WHERE id=%s",(ct,)).fetchone())==("待核验",1);checks+=1
                                        one(passed,True,1)
                                        reset(0)
                                        # Full original research path uses the explicit MX fixture.
                                        recovery_seed("retry",None,2,due=STAMP)
                                        hp,hs=parity_claim("claimed")
                                        with patch.object(CRS,"now_str",return_value=STAMP),patch.object(KNOWLEDGE,"TARGET_FILE",historical_path),patch.object(emailcheck,"check",return_value=passed) as mx:
                                            got=settle_official_isolated(shared_pool,hp,fixture_pages={shared_host:released_crawl},current=now,knowledge=knowledge,fixture_mx={addr:passed})
                                            assert mx.call_count==0;checks+=1
                                            want=CRS.research_customer_contacts(local,cid,research_fn=lambda *a:deepcopy(released_crawl),allow_official_referral=True,allow_intake_hold=True)
                                            IR._persist_official_result(local,hs,IR._valid_customer(local,cid),want,[],current=now);local.commit()
                                            assert got["action"]=="researched" and want["verified_historical_contact_count"]==1 and mx.call_count==1;checks+=1
                                        with admin.transaction():
                                            fields="verify_result,is_do_not_send,email_mx,verified_at,verify_note"
                                            row=admin.execute("SELECT "+fields+" FROM p3_prospect.contacts WHERE id=%s",(ct,)).fetchone()
                                            assert tuple(row)==tuple(local.execute("SELECT "+fields+" FROM contacts WHERE id=?",(ct,)).fetchone())==("通过",0,1,STAMP,"官网同邮箱复核+MX通过；仍需人工审批发送");checks+=1
                                            assert not admin.execute("SELECT 1 FROM p3_prospect.change_log WHERE entity_id=%s AND field='is_do_not_send'",(ct,)).fetchone();checks+=1
                                            assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                        both("DELETE FROM change_log WHERE entity='contacts' AND entity_id=?",(ct,))
                                        both("DELETE FROM contacts WHERE id=?",(ct,))
                                        both("DELETE FROM lanjing_history_links WHERE lanjing_customer_id=?",(cid,))
                                        historical_path.unlink()
                                    check_original_history()
                                    # Explicit fixture-only approval for test cleanup;
                                    # never disable the original protection trigger.
                                    with admin.transaction():
                                        admin.execute("INSERT INTO p3_prospect.lanjing_human_account_decisions(customer_id,decision,actor,reason) VALUES(%s,'exclude','fixture-admin','synthetic fixture cleanup')",(cid,))
                                    both("UPDATE customers SET excluded=1,status='待背调',exclude_reason=? WHERE id=?",(IR.INTAKE.HOLD,cid))
                                    with admin.transaction():
                                        admin.execute("DELETE FROM p3_prospect.lanjing_human_account_decisions WHERE customer_id=%s",(cid,))
                                both("DELETE FROM discovery_source_registry WHERE id LIKE ?",("IR-SRC-%",))
                                both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                                both("DELETE FROM change_log WHERE entity_id=? OR entity_id=?",(recovery_jid,cid))
                            check_shared_execution()
                            # Delete only synthetic fixtures before later tests.
                            both("DELETE FROM email_outbox WHERE id='ir-priority-draft'")
                            both("DELETE FROM crm_intake_research_jobs WHERE customer_id LIKE ?",("ir-claim-%",))
                            both("DELETE FROM crm_customer_intake WHERE customer_id LIKE ?",("ir-claim-%",))
                            both("DELETE FROM customers WHERE id LIKE ?",("ir-claim-%",))
                        # Real original three-layer context with synthetic
                        # same-owner correspondence, quote and catalogue.
                        import ai_commercial_context_service as CTX
                        from ai_sales_draft_service import write as original_write
                        from ai_draft_integrity_service import review as original_review
                        both("INSERT INTO products(code,name,category,aliases) VALUES('AO-1010','Fixture antioxidant','Antioxidants','[]')")
                        profile=dict(local.execute("SELECT * FROM discovery_products WHERE product_code='AO-1010'").fetchone())
                        with admin.transaction():
                            admin.execute("INSERT INTO p3_prospect.discovery_products("+",".join(profile)+") VALUES("+",".join(["%s"]*len(profile))+")",tuple(profile.values()))
                        both("UPDATE customers SET notes='Polyethylene antioxidant application AO-1010' WHERE id='ready'")
                        both("INSERT INTO events(id,customer_id,channel,direction,event_type) VALUES('context-event','ready','email','out','fixture')")
                        both("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_other','context_other','Other fixture','sales')")
                        both("INSERT INTO channel_accounts(id,company_id,channel,address_normalized) VALUES('mail-wrong','LANJING','email','other@example.invalid')")
                        both("INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,subject,body_text,status,sent_at,sales_owner_user_id,mailbox_account_id,crm_event_id) VALUES('context-sent','ready','ready-old',?,'Fixture offer','Our previous offer','sent',?,'usr_recovery_fixture','mail-fixture','context-event')",(addr("ready"),STAMP))
                        both("INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,sent_at,sales_owner_user_id,mailbox_account_id) VALUES('context-other','ready',?,'Other owner','DO NOT SHARE','sent',?,'usr_other','mail-wrong')",(addr("ready"),STAMP))
                        both("INSERT INTO email_inbound(id,customer_id,contact_id,from_addr,body_text,match_status,mailbox_account_id,received_at_bj,imap_folder,imap_uid,kind) VALUES('context-reply','ready','ready-old',?,'Buyer asks about antioxidant','matched','mail-fixture',?,'INBOX',901,'reply')",(addr("ready"),STAMP))
                        both("INSERT INTO email_inbound(id,customer_id,from_addr,body_text,match_status,mailbox_account_id,received_at_bj,imap_folder,imap_uid,kind) VALUES('context-other-reply','ready',?,'DO NOT SHARE','matched','mail-wrong',?,'INBOX',902,'reply')",(addr("ready"),STAMP))
                        both("INSERT INTO quotes(id,customer_id,event_id,product_code,qty,price,currency,created_at) VALUES('context-quote','ready','context-event','AO-1010',1,2,'USD',?)",(STAMP,))
                        import provider_product_identity as PRODUCT_ID
                        identity_fixture=root/"fixture_product_identity.json"
                        identity_fixture.write_text(json.dumps({"records":[]}))
                        def compare_context(cid="ready",contact="ready-alt"):
                            with patch.object(PRODUCT_ID,"PATH",identity_fixture):
                                pg=context_isolated(draft_pool,cid,owner="usr_recovery_fixture",contact=contact,as_of=STAMP)
                                sq=CTX.build(local,cid,owner_user_id="usr_recovery_fixture",contact_id=contact,as_of=STAMP)
                            assert pg.context_hash==sq.context_hash,(pg,sq)
                            return pg,sq
                        pg,sq=compare_context();checks+=1
                        import sqlite3
                        import customer_knowledge_projection as KP
                        import lanjing_unified_contact_directory as DIRECTORY
                        import lanjing_historical_referral_intelligence as REFERRAL
                        import postgres_recovery_history as HISTORY
                        import lanjing_initial_outreach_service as FIRST
                        archive_path=root/"fixture_knowledge.sqlite"
                        with closing(sqlite3.connect(archive_path)) as archive:
                            archive.executescript(KP.SCHEMA)
                            archive.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) VALUES('KID:CUS-99999','CUS-99999','Fixture ready','fixtureready','ready.example.invalid')")
                            archive.execute("INSERT INTO knowledge_evidence(evidence_id,customer_identity_id,legacy_record_type,legacy_record_id,evidence_kind,observed_at,summary) VALUES('fixture-profile','KID:CUS-99999','customer','CUS-99999','company_profile',?,'Historical fixture profile')",(STAMP,))
                            archive.commit()
                        knowledge=HISTORY.IsolatedKnowledge(archive_path,root=root)
                        # Source pinning uses actual bytes, not mtime/size caches.
                        from postgres_writer_source_versions import SourceBundle,publication_lock,publish_private
                        import provider_skill_retrieval as SKILLS
                        skill_fixture=root/"fixture_skill.md"
                        skill_fixture.write_text("original fixture")
                        with patch.object(PRODUCT_ID,"PATH",identity_fixture),patch.object(FIRST.LBC,"SKILL_PATHS",{"foreign_trade_expert":str(skill_fixture)}):
                            bundle=SourceBundle(knowledge)
                            old_revision=PRODUCT_ID.revision()
                            old_skill=SKILLS._source(skill_fixture)
                            old_identity=identity_fixture.read_bytes()
                            with bundle.pin():
                                # Same-length file edit with restored mtime is
                                # not a new version to a pinned invocation.
                                original_stat=skill_fixture.stat()
                                skill_fixture.write_text("modified fixture")
                                os.utime(skill_fixture,ns=(original_stat.st_atime_ns,original_stat.st_mtime_ns))
                                identity_fixture.write_text('{"records":[{"code":"FIXTURE","cas":"1","chemical_name":"Fixture","chemical_family":"Fixture","technical_identity_source":"fixture"}]}')
                                assert SKILLS._source(skill_fixture)==old_skill;checks+=1
                                assert PRODUCT_ID.revision()==old_revision and PRODUCT_ID.facts("FIXTURE","1")=={};checks+=1
                                try:bundle.check()
                                except RuntimeError as exc:assert str(exc)=="recovery_writer_context_changed";checks+=1
                                else:raise AssertionError("Changed source version accepted")
                            identity_fixture.write_bytes(old_identity)
                            skill_fixture.write_text("original fixture")
                            assert SourceBundle(knowledge).revision==bundle.revision;checks+=1
                            with bundle.verify_current():
                                candidate=root/"fixture_skill_next.md"
                                candidate.write_text("modified fixture")
                                try:publish_private(root,candidate,skill_fixture)
                                except BlockingIOError:checks+=1
                                else:raise AssertionError("Publication bypassed shared lock")
                            publish_private(root,candidate,skill_fixture)
                            assert SourceBundle(knowledge).revision!=bundle.revision;checks+=1
                            skill_fixture.write_text("original fixture")
                            journal=Path(str(archive_path)+"-wal")
                            journal.touch()
                            try:SourceBundle(knowledge)
                            except RuntimeError as exc:assert str(exc)=="recovery_writer_archive_not_closed";checks+=1
                            else:raise AssertionError("Live archive accepted")
                            finally:journal.unlink()
                        DIRECTORY.ensure_schema(local)
                        local.execute("CREATE TABLE IF NOT EXISTS lanjing_company_configuration(company_id TEXT PRIMARY KEY,legal_name TEXT,display_name TEXT,sender_email TEXT,signature_brand TEXT,old_history_company TEXT,operational_status TEXT,created_at TEXT)")
                        local.execute("CREATE TABLE IF NOT EXISTS lanjing_history_links(lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT,shared_identity_id TEXT,verified_by TEXT,linked_at TEXT)")
                        local.execute("CREATE TABLE IF NOT EXISTS lanjing_country_release_audit(customer_id TEXT PRIMARY KEY,release_policy TEXT)")
                        local.commit()
                        both("INSERT INTO lanjing_company_configuration(company_id,legal_name,display_name,sender_email,signature_brand,old_history_company,operational_status,created_at) VALUES('LANJING','Fixture','Fixture','alex@lanjingchemical.com','Fixture','LUOKE','active',?)",(STAMP,))
                        from postgres_commercial_context import prepare_recovery_writer_isolated
                        def compare_history():
                            with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(PRODUCT_ID,"PATH",identity_fixture):
                                actual=prepare_recovery_writer_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP,knowledge=knowledge)[2]
                                expected=HISTORY.prepare(local,"ready",addr("ready",True),knowledge=knowledge)
                                import multi_sales_email_policy as SENDER
                                expected.update(SENDER.writer_identity(SENDER.ai_sender_context(local,"ready")))
                            assert actual==expected
                            return actual
                        initial_history=compare_history();checks+=1
                        def check_trial_history():
                            nonlocal checks
                            from postgres_intake_dependency import IntakePort
                            with open_runtime(postgres_root=root,postgres_role=INTAKE_ROLE,postgres_password=intake_password,postgres_schema_contract=contract,max_size=1) as pool:
                                def read(cid,recipient,expect_error=False):
                                    nonlocal checks
                                    outcomes=[]
                                    for engine in ("pg","sqlite"):
                                        try:
                                            with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"):
                                                if engine=="pg":
                                                    with pool.transaction(read_only=True) as c:
                                                        customer,hist=IntakePort(c,root/"intake-dependency-intents").trial_history(cid,recipient,knowledge=knowledge)
                                                else:customer,hist=FIRST._facts(local,cid,recipient,require_link=False,knowledge=knowledge)
                                            outcomes.append((customer,hist))
                                        except FIRST.WorkspaceError as exc:outcomes.append(str(exc))
                                    if expect_error:
                                        assert isinstance(outcomes[0],str) and outcomes[0]==outcomes[1],outcomes
                                    else:
                                        a,b=outcomes
                                        assert isinstance(a,tuple) and isinstance(b,tuple) and a[1]==b[1] and all(a[0][k]==b[0][k] for k in a[0]),outcomes
                                    checks+=1
                                    return outcomes[0]
                                # Real original _facts lookup against the existing private knowledge archive.
                                r=read("ready",addr("ready",True))
                                assert r[1]["evidence"];checks+=1
                                cid="trial-history-no-match"
                                both("INSERT INTO customers(id,name,domain,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,'Fixture no match','no-match-fixture.example','usr_recovery_fixture','Customer Intake','待背调',1,?)",(cid,INTAKE.HOLD))
                                assert read(cid,"buyer@no-match-fixture.example")[1]=={"restrictions":[],"historical_only":{},"evidence":[],"contacts":[]};checks+=1
                                with closing(sqlite3.connect(archive_path)) as archive:
                                    archive.execute("INSERT INTO contact_restrictions(restriction_id,customer_identity_id,channel,address,category,severity,evidence_ref) VALUES('trial-fact-hard','KID:CUS-99999','email',?,'bounce','hard_block','trial-fact-ref')",(addr("ready",True),));archive.commit()
                                r=read("ready",addr("ready",True))
                                assert any(x["severity"]=="hard_block" for x in r[1]["restrictions"]);checks+=1
                                with closing(sqlite3.connect(archive_path)) as archive:
                                    archive.execute("DELETE FROM contact_restrictions WHERE restriction_id='trial-fact-hard'");archive.commit()
                                    archive.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) VALUES('KID:CUS-99995','CUS-99995','Ambiguous trial fixture','ambiguousfixture','ready.example.invalid')");archive.commit()
                                read("ready",addr("ready",True),expect_error=True)
                                both("INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id,shared_identity_id,verified_by,linked_at) VALUES('ready','CUS-99999','KID:CUS-99999','fixture',?)",(STAMP,))
                                read("ready",addr("ready",True))
                                with closing(sqlite3.connect(archive_path)) as archive:
                                    archive.execute("DELETE FROM customer_identity WHERE legacy_customer_id='CUS-99995'");archive.commit()
                                archive_path.rename(root/"trial-history-missing")
                                try:
                                    read("ready",addr("ready",True),expect_error=True)
                                    assert read(cid,"buyer@no-match-fixture.example")[1]["history_lookup_unavailable"];checks+=1
                                finally:(root/"trial-history-missing").rename(archive_path)
                                both("DELETE FROM lanjing_history_links WHERE lanjing_customer_id='ready'")
                                both("DELETE FROM customers WHERE id=?",(cid,))
                        check_trial_history()

                        # Exact original non-trial COPY preparation and central
                        # fingerprint parity, not a second PG-specific policy.
                        from postgres_commercial_context import prepare_copy_writer_isolated
                        import lanjing_verified_research_outreach_service as COPY
                        with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(PRODUCT_ID,"PATH",identity_fixture):
                            customer=dict(local.execute("SELECT * FROM customers WHERE id='ready'").fetchone())
                            person=dict(local.execute("SELECT * FROM contacts WHERE id='ready-alt'").fetchone())
                            historical=initial_history["full_historical_relationship"]
                            prepared=COPY.prepare_copy_context(local,customer,person,historical=historical,warm_context={},parallel_recipient=True)
                            actual=prepare_copy_writer_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP,knowledge=knowledge)
                            assert actual[3]==prepared[0];checks+=1
                            assert actual[4]==COPY.copy_context_digest(local,customer,person,historical,prepared);checks+=1
                            assert actual[3]["business_relation_state"]=="new_named_recipient_existing_company_outbound";checks+=1
                            both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,name,domain,status,customer_id,created_at,updated_at,products_json) VALUES('copy-intake','usr_recovery_fixture','external_agent','copy-fixture','Fixture','ready.example.invalid','created_hold','ready',?,?,?)",(STAMP,STAMP,'["AO-1010"]'))
                            both("INSERT INTO prospect_candidates(id,company_name,domain,crm_customer_id,discovery_status) VALUES('copy-candidate','Fixture','ready.example.invalid','ready','promoted_to_crm')")
                            both("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,observed_at,created_at) VALUES('copy-trade','copy-candidate','manual_trade_public','https://trade.example.invalid/fixture','AO-1010',?,?,?)",('{"relation":"buyer","product_code":"AO-1010","shipment_date":"2026-01-01"}',STAMP,STAMP))
                            updated=COPY.prepare_copy_context(local,customer,person,historical=historical,warm_context={},parallel_recipient=True)
                            pgcopy=prepare_copy_writer_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP,knowledge=knowledge)
                            assert pgcopy[3]==updated[0];checks+=1
                            assert pgcopy[4]==COPY.copy_context_digest(local,customer,person,historical,updated) and pgcopy[4]!=actual[4];checks+=1
                            assert pgcopy[3]["preselected_supplier_offer_hints"][0]["code"]=="AO-1010";checks+=1
                            assert "historical_trade" in json.dumps(pgcopy[3]["buyer_product_decision"]);checks+=1
                            both("DELETE FROM prospect_evidence WHERE id='copy-trade'")
                            both("DELETE FROM prospect_candidates WHERE id='copy-candidate'")
                            both("DELETE FROM crm_customer_intake WHERE id='copy-intake'")
                        def check_trial_copy_context():
                            nonlocal checks
                            import lanjing_intake_trial_service as TRIAL
                            import first_touch_evidence_brief as BRIEF
                            import first_touch_business_quality as QUALITY
                            import first_touch_grade_confidence as CONF
                            import lanjing_intake_progress_service as PROGRESS
                            from postgres_commercial_context import ContextPort
                            cid="trial-copy-fixture";ct="trial-copy-contact"
                            host="trial-copy.example.invalid"
                            page="https://"+host+"/products"
                            payload={"official_evidence":1,"official_findings":[{"site":"https://"+host,
                                "application_page_excerpts":[{"source_url":page,"excerpt":"We manufacture polyethylene HDPE pipes and extruded fittings for water supply."}],
                                "product_matches":[{"product_code":"AO-1010","match_type":"medium","evidence":[{"source_url":page,"match_type":"medium","matched_terms":["HDPE","pipes"]}]}]}]}
                            both("INSERT INTO customers(id,name,domain,owner_user_id,country,source_primary,status,excluded,exclude_reason) VALUES(?,'Fixture Pipe Manufacturer',?,'usr_recovery_fixture','Turkey','Customer Intake','待背调',1,?)",(cid,host,INTAKE.HOLD))
                            both("INSERT INTO contacts(id,customer_id,name,role,role_class,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,'Fixture Buyer','Purchasing Manager','采购',?,?,'通过',1,?,0)",(ct,cid,"buyer@"+host,"Agent官网研究:"+page,STAMP))
                            both("INSERT INTO crm_customer_intake(id,customer_id,owner_user_id,source,request_key,status,created_at,updated_at,products_json) VALUES('trial-copy-source',?,'usr_recovery_fixture','manual_quick','trial-copy-source','created_hold',?,?,?)",(cid,STAMP,STAMP,json.dumps(['AO-1010'])))
                            both("INSERT INTO crm_intake_research_jobs(id,intake_id,customer_id,status,attempts,due_at,created_at,updated_at,result_json) VALUES('trial-copy-job','trial-copy-source',?,'done',1,?,?,?,?)",(cid,STAMP,STAMP,STAMP,json.dumps(payload)))
                            both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,updated_at) VALUES(?,'pending',1,?,?)",(cid,STAMP,STAMP))
                            import lanjing_historical_referral_intelligence as REFERRAL
                            empty=REFERRAL.provider_history_pack({"restrictions":[],"historical_only":{},"evidence":[],"contacts":[]},company_domain=host)
                            def compare(**flags):
                                nonlocal checks
                                c0=dict(local.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
                                person=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone())
                                sqbrief=BRIEF.from_research(local,cid,host)
                                sqscope=QUALITY.brief(local,c0)
                                sqwarm=TRIAL._trial_warm_context(c0,person,history_pack=empty,official=sqbrief,scope=sqscope,**flags)
                                sqtrace={};pgtrace={}
                                with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(PRODUCT_ID,"PATH",identity_fixture):
                                    sq=COPY.prepare_copy_context(local,c0,person,historical=empty,warm_context=sqwarm,trial_inquiry_mode=True,rejection_info=sqtrace)
                                    with draft_pool.transaction(read_only=True) as c:
                                        repo=ContextPort(c)
                                        pgbrief=BRIEF.from_research(c,cid,host,repository=repo)
                                        pgscope=QUALITY.brief(c,c0,repository=repo)
                                        assert pgbrief==sqbrief and pgscope==sqscope;checks+=1
                                        assert CONF.evaluate(c,cid,host,pgbrief["application_fit_products"],repository=repo)==CONF.evaluate(local,cid,host,sqbrief["application_fit_products"]);checks+=1
                                        assert PROGRESS.project(c,cid,repository=repo.trial_progress)["technical_application_opportunities"]==PROGRESS.project(local,cid)["technical_application_opportunities"];checks+=1
                                        warm=TRIAL._trial_warm_context(c0,person,history_pack=empty,official=pgbrief,scope=pgscope,**flags)
                                        assert warm==sqwarm;checks+=1
                                        pg=COPY.prepare_copy_context(c,c0,person,historical=empty,warm_context=warm,trial_inquiry_mode=True,rejection_info=pgtrace,repository=repo)
                                        assert pg==sq,(pgtrace,sqtrace);checks+=1
                                        assert COPY.copy_context_digest(c,c0,person,empty,pg,repository=repo)==COPY.copy_context_digest(local,c0,person,empty,sq);checks+=1
                                        assert pgtrace==sqtrace;checks+=1
                                        # Same original post-Provider policy; no paid call or yield write.
                                        proposal={"suggested_subject":"Antioxidant supply for polymer processing","suggested_body":"Dear Fixture Buyer,\n\nWe supply antioxidants for polymer processing. Would your team be interested in discussing relevant grades?","focus_products":[],"confidence":0.96,"risk_flags":[]}
                                        t1={};t2={}
                                        a=COPY.review_copy_proposal(c,c0,person,proposal,pg,historical=empty,warm_context=warm,trial_inquiry_mode=True,rejection_info=t1,record_yield=False,repository=repo)
                                        b=COPY.review_copy_proposal(local,c0,person,proposal,sq,historical=empty,warm_context=sqwarm,trial_inquiry_mode=True,rejection_info=t2,record_yield=False)
                                        assert a==b and t1==t2,(a,b,t1,t2);checks+=1
                                return sqwarm,sq
                            ordinary,_=compare()
                            assert ordinary["official_evidence_quality"]!="insufficient";checks+=1
                            both("UPDATE customers SET name='Fixture Group - Woven Sacks' WHERE id=?",(cid,))
                            group,_=compare()
                            assert group["official_evidence_quality"]=="group_only" and group["application_fit_products"]==[] and group["evidence"]==[];checks+=1
                            both("UPDATE customers SET name='Fixture Card Manufacturer' WHERE id=?",(cid,))
                            both("UPDATE crm_customer_intake SET notes='历史展会名片；主营塑料母粒；关注抗氧剂 AO-1010' WHERE customer_id=?",(cid,))
                            compare(card_first=True,card_note_route=True)
                            both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                            both("DELETE FROM crm_intake_research_jobs WHERE customer_id=?",(cid,))
                            both("DELETE FROM crm_customer_intake WHERE customer_id=?",(cid,))
                            both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                            both("DELETE FROM customers WHERE id=?",(cid,))
                        check_trial_copy_context()
                        def check_trial_canonical_draft():
                            nonlocal checks
                            import agent_work_service as AWS
                            import multi_sales_email_policy as SENDER
                            import email_outbox_service as EOS
                            from postgres_recovery_draft_preflight import RecoverySwapPort
                            from postgres_writer_consistency import acquire
                            cid="trial-draft-fixture-canonical";ct="trial-draft-fixture-contact";tid="trial-draft-fixture-task"
                            host="trial-draft-fixture.com"
                            both("INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded) VALUES(?,'Fixture Buyer',?,'Turkey','Europe/Istanbul','usr_recovery_fixture','Customer Intake','待开发',0)",(cid,host))
                            both("INSERT INTO contacts(id,customer_id,name,role,role_class,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,'Fixture Buyer','Purchasing Manager','采购',?,'Agent官网研究:https://trial-draft-fixture.com/contact','通过',1,?,0)",(ct,cid,"buyer@"+host,STAMP))
                            both("INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,note,created_at,updated_at) VALUES(?,?,'审核澜晶新接入客户试探性首封邮件',?,'waiting','B','open',0,'first_touch','awaiting_email_approval',1,'fixture',?,?)",(tid,cid,STAMP,STAMP,STAMP))
                            customer=dict(local.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
                            contact=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone())
                            with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(AWS,"now_str",return_value=STAMP),patch.object(AWS,"_safe_send_time",return_value={"send_at_beijing":STAMP,"note":""}),open_runtime(postgres_root=root,postgres_role=swap_role,postgres_password=swap_password,postgres_schema_contract=contract,max_size=1) as pool:
                                sender=SENDER.ai_sender_context(local,cid)
                                draft={"subject":"Antioxidant supply","body":"Dear Fixture Buyer,\n\nWe supply antioxidants for polymer processing. Would your team be interested in relevant grades?","provider":{"mode":"codex","model":"fixture"},"sender_binding":SENDER.writer_identity(sender),"prompt_version":"fixture","metadata":{"synthetic_fixture":True,"trial_inquiry_only":True,"human_approval_required":True}}
                                # writer_identity nests sender_identity; the constructor expects raw binding.
                                draft["sender_binding"]={k:sender[k] for k in ("user_id","mailbox_account_id","signature_hash")}
                                def call(d,*,fail=False):
                                    with pool.transaction() as c:
                                        port=RecoverySwapPort(c)
                                        port.approval_store().lock();port.qev_repo.admission_lock();acquire(c)
                                        result=AWS._create_email_draft(c,customer,contact,tid,ct,"not_contacted",d,actor="lanjing_intake_trial_worker",repository=port)
                                        if fail:raise RuntimeError("fixture rollback")
                                        return result
                                bad={**draft,"sender_binding":{}}
                                pg=call(bad)
                                sq=AWS._create_email_draft(local,customer,contact,tid,ct,"not_contacted",bad,actor="lanjing_intake_trial_worker")
                                assert pg==sq and not pg["created"],(pg,sq);checks+=1
                                try:call(draft,fail=True)
                                except RuntimeError as exc:assert str(exc)=="fixture rollback";checks+=1
                                else:raise AssertionError("Expected fixture rollback")
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                pg=call(draft)
                                sq=AWS._create_email_draft(local,customer,contact,tid,ct,"not_contacted",draft,actor="lanjing_intake_trial_worker");local.commit()
                                assert pg["created"] and sq["created"],(pg,sq);checks+=1
                                fields="customer_id,contact_id,task_id,to_addr,cc,subject,body_text,body_html,attachments_json,send_at_beijing,status,approval_status,content_hash,sales_owner_user_id,mailbox_account_id,sender_identity_hash,signature_snapshot_hash,ai_provider,ai_model,ai_prompt_version,ai_metadata_json,approved_at,scheduled_at,sent_at"
                                with admin.transaction():
                                    a=admin.execute("SELECT "+fields+" FROM p3_prospect.email_outbox WHERE id=%s",(pg["outbox_id"],)).fetchone()
                                    b=local.execute("SELECT "+fields+" FROM email_outbox WHERE id=?",(sq["outbox_id"],)).fetchone()
                                    assert tuple(a)==tuple(b),(tuple(a),tuple(b));checks+=1
                                    assert tuple(a[-3:])==(None,None,None);checks+=1
                                    assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity='email_outbox' AND entity_id=%s AND field='created'",(pg["outbox_id"],)).fetchone()[0]==1;checks+=1
                                again=call(draft)
                                assert not again["created"] and again["outbox_id"]==pg["outbox_id"];checks+=1
                                with admin.transaction():
                                    admin.execute("DELETE FROM p3_prospect.change_log WHERE entity='email_outbox' AND entity_id=%s",(pg["outbox_id"],))
                                    admin.execute("DELETE FROM p3_prospect.email_outbox WHERE id=%s",(pg["outbox_id"],))
                                local.execute("DELETE FROM change_log WHERE entity='email_outbox' AND entity_id=?",(sq["outbox_id"],))
                                local.execute("DELETE FROM email_outbox WHERE id=?",(sq["outbox_id"],));local.commit()
                                # Full ordinary trial write transaction: original
                                # final gates run against actual private database.
                                import lanjing_intake_trial_service as TRIAL
                                import postgres_recovery_final_review as FINAL
                                from postgres_recovery_draft_preflight import settle_trial_draft_isolated
                                cid2="trial-draft-fixture-held";ct2=cid2+"-contact";email="buyer@trial-draft-held.com"
                                both("INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,'Fixture Held Buyer','trial-draft-held.com','Turkey','Europe/Istanbul','usr_recovery_fixture','Customer Intake','待背调',1,?)",(cid2,INTAKE.HOLD))
                                both("INSERT INTO contacts(id,customer_id,name,role,role_class,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,'Fixture Buyer','Purchasing Manager','采购',?,'Agent官网研究:https://trial-draft-held.com/contact','通过',1,?,0)",(ct2,cid2,email,STAMP))
                                both("INSERT INTO crm_customer_intake(id,customer_id,owner_user_id,source,request_key,status,created_at,updated_at) VALUES('trial-draft-fixture-source',?,'usr_recovery_fixture','manual_quick','trial-draft-fixture-source','created_hold',?,?)",(cid2,STAMP,STAMP))
                                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,updated_at) VALUES(?,'pending',1,?,?)",(cid2,STAMP,STAMP))
                                both("INSERT INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES(?,'passed','valid',1,0,0,?,?,'2026-12-14 00:00:00')",(email,STAMP,STAMP))
                                def untouched():
                                    nonlocal checks
                                    with admin.transaction():
                                        assert tuple(admin.execute("SELECT excluded,status,exclude_reason FROM p3_prospect.customers WHERE id=%s",(cid2,)).fetchone())==(1,"待背调",INTAKE.HOLD);checks+=1
                                        assert tuple(admin.execute("SELECT stage,attempts,outbox_id FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(cid2,)).fetchone())==("pending",1,None);checks+=1
                                        for t in ("tasks","email_outbox"):
                                            assert not admin.execute("SELECT 1 FROM p3_prospect."+t+" WHERE customer_id=%s",(cid2,)).fetchone();checks+=1
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.change_log WHERE entity='customers' AND entity_id=%s",(cid2,)).fetchone();checks+=1
                                with patch.object(TRIAL,"now_str",return_value=STAMP),patch.object(TRIAL,"_time",return_value=datetime.fromisoformat(STAMP)):
                                    try:settle_trial_draft_isolated(pool,cid2,ct2,draft={**draft,"subject":"Re: Antioxidant supply"},knowledge=knowledge)
                                    except FINAL.Rejected as exc:assert "首次开发不能伪造 Re/Fw 邮件线程" in exc.reasons,exc.reasons;checks+=1
                                    else:raise AssertionError("Original final review rejected draft committed")
                                    untouched()
                                    with patch.object(TRIAL,"_complete_trial_draft",side_effect=RuntimeError("late trial failure")):
                                        try:settle_trial_draft_isolated(pool,cid2,ct2,draft=draft,knowledge=knowledge)
                                        except RuntimeError as exc:assert str(exc)=="late trial failure",str(exc);checks+=1
                                        else:raise AssertionError("Partial trial committed")
                                    untouched()
                                    result=settle_trial_draft_isolated(pool,cid2,ct2,draft=draft,knowledge=knowledge)
                                    assert result["action"]=="draft_waiting_approval" and not result["sent"] and not result["approved"];checks+=1
                                    # Exact SQLite original sequence, including its own final gates.
                                    fresh=TRIAL._entry(local,cid2)
                                    current=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct2,)).fetchone())
                                    _,hist=FIRST._facts(local,cid2,email,require_link=False,knowledge=knowledge)
                                    assert not TRIAL._hard_errors(local,fresh,current,hist);checks+=1
                                    assert TRIAL._release_trial_hold(local,cid2,STAMP)==1
                                    TRIAL._audit_trial_release(local,cid2,False)
                                    tid2=TRIAL._insert_trial_task(local,cid2,current,STAMP,False)
                                    sq=AWS._create_email_draft(local,{**fresh,"excluded":0,"status":"待开发"},current,tid2,ct2,"not_contacted",draft,actor="lanjing_intake_trial_worker")
                                    assert sq["created"],sq
                                    mail=dict(local.execute("SELECT * FROM email_outbox WHERE id=?",(sq["outbox_id"],)).fetchone())
                                    assert not (FIRST.approval_errors(local,mail,knowledge=knowledge)+EOS.outbound_closing_errors(mail,conn=local)+EOS.mandatory_ai_source_errors(mail,local));checks+=1
                                    TRIAL._complete_trial_draft(local,cid2,ct2,sq["outbox_id"],False);local.commit()
                                with admin.transaction():
                                    for t,cols,where,key in (("customers","status,excluded,exclude_reason,updated_at","id",cid2),("crm_intake_trial_jobs","stage,last_error,attempts,next_attempt_at,updated_at,contact_id","customer_id",cid2),("tasks","action,due_date,kind,priority,status,is_send,task_type,processing_state,requires_approval,note,created_at,updated_at","customer_id",cid2),("email_outbox","subject,body_text,body_html,content_hash,status,approval_status,approved_at,scheduled_at,sent_at,mailbox_account_id,signature_snapshot_hash,ai_metadata_json","customer_id",cid2)):
                                        a=admin.execute("SELECT "+cols+" FROM p3_prospect."+t+" WHERE "+where+"=%s",(key,)).fetchone()
                                        b=local.execute("SELECT "+cols+" FROM "+t+" WHERE "+where+"=?",(key,)).fetchone()
                                        assert tuple(a)==tuple(b),(t,tuple(a),tuple(b));checks+=1
                                    assert admin.execute("SELECT outbox_id FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id=%s",(cid2,)).fetchone()[0]==result["outbox_id"];checks+=1
                                    assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity='customers' AND entity_id=%s AND actor='lanjing_intake_trial_worker'",(cid2,)).fetchone()[0]==2;checks+=1
                                    admin.execute("DELETE FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid2,))
                                    admin.execute("DELETE FROM p3_prospect.tasks WHERE customer_id=%s",(cid2,))
                                local.execute("DELETE FROM email_outbox WHERE customer_id=?",(cid2,));local.execute("DELETE FROM tasks WHERE customer_id=?",(cid2,));local.commit()
                                both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid2,))
                                both("DELETE FROM crm_customer_intake WHERE customer_id=?",(cid2,))
                                both("DELETE FROM crm_qev_verifications WHERE email=?",(email,))
                                both("DELETE FROM contacts WHERE id=?",(ct2,))
                            both("DELETE FROM tasks WHERE id=?",(tid,))
                            both("DELETE FROM contacts WHERE id=?",(ct,))
                            # keep open synthetic account until cluster teardown, respecting customer delete protection.
                        check_trial_canonical_draft()

                        assert initial_history["full_historical_relationship"]["archived_company_background"]=="Historical fixture profile";checks+=1
                        digest=DIRECTORY._digest(DIRECTORY._contacts(local,"ready"))
                        both("INSERT INTO unified_customer_relationships(customer_id,snapshot_revision,contact_digest,synced_at) VALUES('ready','fixture',?,?)",(digest,STAMP))
                        both("INSERT INTO unified_contact_records(customer_id,email,person_identity_id,email_aliases_json,name,role,role_score,contact_kind,provenance_json,current_contact_id,luoke_contact_ids_json,explicit_referral_refs_json,effective_do_not_send,eligible_for_lanjing,updated_at) VALUES('ready',?,'fixture-person','[]','Fixture Buyer','Purchasing Manager',100,'named','[]','ready-alt','[]','[]',0,1,?)",(addr("ready",True),STAMP))
                        directory_history=compare_history();checks+=1
                        assert directory_history["history_digest"]!=initial_history["history_digest"];checks+=1
                        both("UPDATE contacts SET name='Updated Fixture Buyer' WHERE id='ready-alt'")
                        stale=compare_history();checks+=1
                        assert stale["history_digest"]!=directory_history["history_digest"];checks+=1
                        both("UPDATE contacts SET name='Fixture Buyer' WHERE id='ready-alt'")
                        both("DELETE FROM unified_contact_records WHERE customer_id='ready'")
                        both("DELETE FROM unified_customer_relationships WHERE customer_id='ready'")
                        # Hard suppression is independent of historical review status.
                        with closing(sqlite3.connect(archive_path)) as archive:
                            archive.execute("INSERT INTO contact_restrictions(restriction_id,customer_identity_id,channel,address,category,severity,evidence_ref) VALUES('fixture-hard','KID:CUS-99999','email',?,'bounce','hard_block','fixture-evidence')",(addr("ready",True),));archive.commit()
                        for engine in ("pg","sqlite"):
                            try:
                                with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(PRODUCT_ID,"PATH",identity_fixture):
                                    if engine=="pg":prepare_recovery_writer_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP,knowledge=knowledge)
                                    else:HISTORY.prepare(local,"ready",addr("ready",True),knowledge=knowledge)
                            except FIRST.WorkspaceError as exc:assert "historical_restriction" in str(exc);checks+=1
                            else:raise AssertionError("Archived hard restriction ignored")
                        with closing(sqlite3.connect(archive_path)) as archive:
                            archive.execute("UPDATE contact_restrictions SET severity='manual_review_hold'");archive.commit()
                        compare_history();checks+=1
                        with closing(sqlite3.connect(archive_path)) as archive:
                            archive.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) VALUES('KID:CUS-99998','CUS-99998','Ambiguous fixture','ambiguousfixture','ready.example.invalid')");archive.commit()
                        with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(PRODUCT_ID,"PATH",identity_fixture):
                            try:prepare_recovery_writer_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP,knowledge=knowledge)
                            except FIRST.WorkspaceError:checks+=1
                            else:raise AssertionError("Ambiguous archive identity accepted")
                        with closing(sqlite3.connect(archive_path)) as archive:
                            archive.execute("DELETE FROM customer_identity WHERE legacy_customer_id='CUS-99998'");archive.commit()
                        both("INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id,shared_identity_id,verified_by,linked_at) VALUES('ready','CUS-99999','KID:CUS-99999','fixture',?)",(STAMP,))
                        compare_history();checks+=1
                        archive_path.rename(root/"fixture_knowledge.missing")
                        try:
                            with patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.object(PRODUCT_ID,"PATH",identity_fixture):
                                try:prepare_recovery_writer_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP,knowledge=knowledge)
                                except FIRST.WorkspaceError:checks+=1
                                else:raise AssertionError("Linked archive outage ignored")
                                both("DELETE FROM lanjing_history_links WHERE lanjing_customer_id='ready'")
                                unavailable=compare_history()
                                assert unavailable["full_historical_relationship"]["full_source_ledger"]["history_lookup_unavailable"];checks+=1
                        finally:(root/"fixture_knowledge.missing").rename(archive_path)

                        from postgres_commercial_context import prepare_first_touch_isolated
                        import email_engagement_service as ENG
                        ENG.migrate_empty_schema(local);local.commit()
                        import ai_writing_first_touch_adapter as ADAPTER
                        for eid,uid in (("context-sent","usr_recovery_fixture"),("context-other","usr_other")):
                            both("INSERT INTO email_engagement_manifests(email_id,customer_id,contact_id,sender_user_id,rendered_hash,policy_version,created_at_utc) VALUES(?,'ready','ready-old',?,'fixture','fixture',?)",(eid,uid,STAMP))
                            both("INSERT INTO email_engagement_links(link_id,email_id,destination_url,product_category,grade_hint) VALUES(?,?,?,'Antioxidants','AO-1010')",(eid+"-link",eid,"https://example.invalid/"+eid))
                            both("INSERT INTO email_engagement_observations(event_id,email_id,customer_id,contact_id,kind,observed_at_utc,link_id,dedup_key,created_at_utc) VALUES(?,?,'ready','ready-old','click',?,?,?,?)",(eid+"-click",eid,STAMP,eid+"-link",eid+"-dedup",STAMP))
                        with patch.object(PRODUCT_ID,"PATH",identity_fixture):
                            prepared,signals=prepare_first_touch_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="ready-alt",as_of=STAMP)
                        local_signals=ENG.ai_context(local,"ready",actor="usr_recovery_fixture")
                        assert signals==local_signals and len(signals["link_interest"])==1 and not signals["buyer_product_interest_confirmed"];checks+=1
                        inputs=[];traces=[{},{}]
                        raw={"suggested_subject":"Antioxidant supply","suggested_body":"Hello Fixture Buyer, we supply AO-1010.","focus_products":["AO-1010"]}
                        legacy={"as_of":STAMP,"sender_identity":{"display_name":"Fixture"},"constraints":{"channel":"email"}}
                        def capture(payload):
                            inputs.append(payload)
                            return raw
                        actual=ADAPTER.generate_prepared(prepared,legacy,legacy_provider=capture,engagement=lambda:signals,trace=traces[0])
                        expected=ADAPTER.generate_prepared(sq,legacy,legacy_provider=capture,engagement=lambda:local_signals,trace=traces[1])
                        assert actual==expected and inputs[0]==inputs[1] and traces[0]==traces[1];checks+=1
                        assert inputs[0]["engagement"]==signals and "engagement_policy" in inputs[0] and inputs[0]["sender_identity"]==legacy["sender_identity"];checks+=1
                        assert len(inputs)==2;checks+=1
                        for sql in ("DELETE FROM email_engagement_observations WHERE customer_id='ready'","DELETE FROM email_engagement_links WHERE email_id IN ('context-sent','context-other')","DELETE FROM email_engagement_manifests WHERE email_id IN ('context-sent','context-other')"):
                            both(sql)

                        assert [x["id"] for x in pg.correspondence["sent_email"]]==["context-sent"];checks+=1
                        assert [x["id"] for x in pg.correspondence["inbound_email"]]==["context-reply"];checks+=1
                        assert [x["id"] for x in pg.correspondence["quote_history"]]==["context-quote"];checks+=1
                        assert any(x.claim_key=="verified_buyer_message" for x in pg.evidence);checks+=1
                        assert any(x["code"]=="AO-1010" for x in pg.seller_catalogue);checks+=1
                        assert any(x["code"]=="AO-1010" for x in pg.seller_offer_candidates);checks+=1
                        for result in ({"suggested_subject":"Antioxidant supply","suggested_body":"Hello Fixture Buyer, we supply AO-1010.","focus_products":["AO-1010"]},
                                       {"suggested_subject":"Antioxidant supply","suggested_body":"We supply AO-999999.","focus_products":["AO-999999"]}):
                            proposal,review=exercise_writer_fixture(pg,result=result)
                            expected=original_write(sq,provider=lambda _:result)
                            assert proposal==expected and review==original_review(sq,expected);checks+=1
                            assert review.ready_for_human_review==("999999" not in result["suggested_body"]);checks+=1
                        try:context_isolated(draft_pool,"ready",owner="usr_other",contact="ready-alt",as_of=STAMP)
                        except PermissionError:checks+=1
                        else:raise AssertionError("Wrong owner context")
                        try:context_isolated(draft_pool,"ready",owner="usr_recovery_fixture",contact="purpose-buyer",as_of=STAMP)
                        except ValueError:checks+=1
                        else:raise AssertionError("Wrong customer contact")
                        with admin.transaction():admin.execute("REVOKE SELECT(body_text) ON p3_prospect.email_inbound FROM "+draft_role)
                        try:compare_context()
                        except PermissionError:checks+=1
                        else:raise AssertionError("Missing evidence privilege silently ignored")
                        with admin.transaction():admin.execute("GRANT SELECT(body_text) ON p3_prospect.email_inbound TO "+draft_role)
                        assert compare_context()[0].context_hash==pg.context_hash;checks+=1
                        # Restore original recovery fixtures before other gates.
                        for sql in ("DELETE FROM quotes WHERE id='context-quote'","DELETE FROM email_inbound WHERE id IN ('context-reply','context-other-reply')","DELETE FROM email_outbox WHERE id IN ('context-sent','context-other')","DELETE FROM activity_attribution WHERE event_id='context-event'","DELETE FROM events WHERE id='context-event'","DELETE FROM channel_accounts WHERE id='mail-wrong'","DELETE FROM crm_users WHERE id='usr_other'","UPDATE customers SET notes=NULL WHERE id='ready'"):
                            both(sql)
                        both("UPDATE customers SET source_primary='Prospect Discovery',source_ref='purpose-prospect',domain='purpose.example.invalid' WHERE id='purpose'")
                        both("INSERT INTO prospect_candidates(id,company_name,domain,crm_customer_id,discovery_status) VALUES('purpose-prospect','Fixture','purpose.example.invalid','purpose','promoted_to_crm')")
                        both("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at) VALUES('context-page','purpose-prospect','website_page','https://purpose.example.invalid/products','Polyethylene compounds and AO-1010 antioxidants',?)",(STAMP,))
                        both("INSERT INTO prospect_product_matches(id,candidate_id,product_code,match_type,match_score,reason) VALUES('context-match','purpose-prospect','AO-1010','strong',90,'fixture')")
                        pg,sq=compare_context("purpose","purpose-buyer");checks+=1
                        assert any(x.claim_key=="official_product_listing_not_purchase" for x in pg.evidence);checks+=1
                        both("DELETE FROM prospect_product_matches WHERE id='context-match'")
                        both("DELETE FROM prospect_evidence WHERE id='context-page'")
                        with admin.transaction():admin.execute("DELETE FROM p3_prospect.discovery_products WHERE product_code='AO-1010'")
                        both("DELETE FROM products WHERE code='AO-1010'")
                        saved=dict(local.execute("SELECT * FROM contacts WHERE id='purpose-buyer'").fetchone())
                        both("UPDATE contacts SET source=?,verify_note=?,notes=? WHERE id='purpose-buyer'",("External Agent API:public_procurement_research:https://purpose.example.invalid/contact","公开名录采购部门邮箱MX技术通过","证据等级：已读取源页面；buyer@purpose.example.invalid"))
                        def compare_proc():
                            with draft_pool.transaction(read_only=True) as c:
                                port=RecoveryDraftPort(c)
                                pg=PROC.assessment(c,"purpose",repository=port.procurement,evidence=port.identity)
                                sq=PROC.assessment(local,"purpose")
                                assert pg==sq,(pg,sq)
                                return pg
                        result_proc=compare_proc();assert result_proc["selected_contact_id"]=="purpose-buyer",(result_proc,dict(local.execute("SELECT * FROM contacts WHERE id='purpose-buyer'").fetchone()));checks+=1
                        assert admit()["admission_snapshot_passed"];checks+=1
                        both("UPDATE crm_qev_verifications SET verdict='invalid' WHERE email='buyer@purpose.example.invalid'")
                        assert not compare_proc()["ready"];checks+=1
                        both("UPDATE crm_qev_verifications SET verdict='valid' WHERE email='buyer@purpose.example.invalid'")
                        with patch.dict(os.environ,{"CRM_PROSPECT_POST_PROMOTION_V3":"1"}):
                            both("INSERT INTO tasks(id,customer_id,status,task_type,processing_state,is_send) VALUES('purpose-business-review','purpose','open',?,?,0)",(POST.TYPE,POST.REVIEW))
                            assert not compare_proc()["ready"];checks+=1
                            reject("recipient_prewrite_research_pending");checks+=1
                            both("DELETE FROM tasks WHERE id='purpose-business-review'")
                        # Named official buyer outranks a verified department.
                        # Original page span is required; metadata alone is not enough.
                        both("INSERT INTO contacts(id,customer_id,name,role,email,verify_result,email_mx,verified_at,source) VALUES('purpose-named','purpose','Alice Fixture','Procurement Manager','alice@purpose.example.invalid','通过',1,?,'fixture')",(STAMP,))
                        both("INSERT INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at) VALUES('alice@purpose.example.invalid','passed','valid',1,0,0,?,?)",(STAMP,STAMP))
                        url="https://purpose.example.invalid/team"
                        page="Alice Fixture Procurement Manager alice@purpose.example.invalid"
                        both("INSERT INTO prospect_contacts(id,candidate_id,name,job_title,role_type,email,verification_status,source_type,source_url,source_text) VALUES('purpose-named-proof','purpose-prospect','Alice Fixture','Procurement Manager','procurement','alice@purpose.example.invalid','accepted','company_website',?,?)",(url,page))
                        assert compare_proc()["selected_contact_id"]=="purpose-buyer";checks+=1
                        from datetime import datetime as wall_clock
                        both("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at) VALUES('purpose-page','purpose-prospect','website_page',?,?,?)",(url,page,wall_clock.now().strftime("%Y-%m-%d %H:%M:%S")))
                        assert compare_proc()["selected_contact_id"]=="purpose-named";checks+=1
                        reject("recipient_prewrite_research_pending");checks+=1
                        both("UPDATE prospect_evidence SET raw_text=? WHERE id='purpose-page'",(page+" another@purpose.example.invalid",))
                        assert compare_proc()["selected_contact_id"]=="purpose-buyer";checks+=1
                        both("DELETE FROM prospect_evidence WHERE id='purpose-page'")
                        both("DELETE FROM prospect_contacts WHERE id='purpose-named-proof'")
                        both("DELETE FROM crm_qev_verifications WHERE email='alice@purpose.example.invalid'")
                        both("DELETE FROM contacts WHERE id='purpose-named'")
                        both("UPDATE contacts SET source=?,verify_note=?,notes=? WHERE id='purpose-buyer'",tuple(saved[k] for k in ("source","verify_note","notes")))
                        both("UPDATE customers SET source_primary=NULL,source_ref=NULL WHERE id='purpose'")
                        both("DELETE FROM prospect_candidates WHERE id='purpose-prospect'")
                        with draft_pool.transaction(read_only=True) as c:
                            port=RecoveryDraftPort(c)
                            try:GENERIC.before_new_cold_draft(c,"research","info@research.example.invalid",repository=port)
                            except NotImplementedError as exc:assert "generic_prewrite_ledger_write_not_integrated" in str(exc);checks+=1
                            else:raise AssertionError("Unintegrated generic ledger allowed")
                        # Original durable generic prewrite ledger, exact
                        # synthetic purpose job, no provider or draft writes.
                        from datetime import date
                        both("UPDATE contacts SET is_do_not_send=1 WHERE id='purpose-buyer'")
                        both("UPDATE crm_contact_recovery_jobs SET selected_contact_id='purpose-info' WHERE customer_id='purpose'")
                        with open_runtime(postgres_root=root,postgres_role=prewrite_role,postgres_password=prewrite_password,postgres_schema_contract=contract,max_size=1) as prewrite_pool:
                            def prep(day):
                                pg=prepare_generic_isolated(prewrite_pool,jid,today=day)
                                sq=GENERIC.before_new_cold_draft(local,"purpose","info@purpose.example.invalid",today=day);local.commit()
                                assert pg=={**sq,"ai_authorized":False,"created":False,"sent":False},(pg,sq)
                                return pg
                            start=date(2026,11,30)
                            from postgres_recovery_draft_preflight import GenericPrewritePort
                            try:
                                with prewrite_pool.transaction() as c:
                                    port=GenericPrewritePort(c)
                                    port.qev_repo.admission_lock()
                                    assert not GENERIC.before_new_cold_draft(c,"purpose","info@purpose.example.invalid",today=start,repository=port)["allowed"]
                                    raise RuntimeError("fixture_rollback")
                            except RuntimeError as exc:assert str(exc)=="fixture_rollback"
                            with prewrite_pool.transaction(read_only=True) as c:
                                assert not c.execute("SELECT 1 FROM lanjing_generic_prewrite_reviews WHERE customer_id='purpose'").fetchone();checks+=1
                            assert not prep(start)["allowed"];checks+=1
                            assert not prep(start)["allowed"];checks+=1
                            with prewrite_pool.transaction(read_only=True) as c:
                                assert c.execute("SELECT count(*) FROM lanjing_generic_prewrite_reviews WHERE customer_id='purpose'").fetchone()[0]==1;checks+=1
                                assert c.execute("SELECT started_at,deadline_date,base_research_attempts,state FROM lanjing_generic_prewrite_reviews WHERE customer_id='purpose'").fetchone()[:]==tuple(local.execute("SELECT started_at,deadline_date,base_research_attempts,state FROM lanjing_generic_prewrite_reviews WHERE customer_id='purpose'").fetchone());checks+=1
                            # Scheduler retries and duplicate receipts are not
                            # independent completed AI research attempts.
                            for column in ("receipt_source","receipt_id"):
                                if column not in {r["name"] for r in local.execute("PRAGMA table_info(provider_call_audit)")}:local.execute("ALTER TABLE provider_call_audit ADD COLUMN "+column+" TEXT")
                            local.commit()
                            for n,receipt,status,source in ((1,"fixture-receipt","completed","new_codex_execution"),(2,"fixture-receipt","completed","new_codex_execution"),(3,"other","failed","new_codex_execution"),(4,"legacy","completed","legacy")):
                                both("INSERT INTO provider_call_audit(id,customer_id,task_name,prompt_version,provider_mode,skill_routing_version,status,started_at,receipt_source,receipt_id) VALUES(?,'purpose','discover_procurement_contacts_v1','fixture','codex','fixture',?,?,?,?)",("fixture-prewrite-"+str(n),status,STAMP,source,receipt))
                            assert prep(start)["attempts"]==1;checks+=1
                            # A later named route still takes precedence.
                            both("UPDATE contacts SET is_do_not_send=0 WHERE id='purpose-buyer'")
                            assert not prep(start)["allowed"];checks+=1
                            both("UPDATE contacts SET is_do_not_send=1 WHERE id='purpose-buyer'")
                            # Missing completed procurement outcome blocks deadline fallback on both engines.
                            assert not prep(date(2026,12,4))["allowed"];checks+=1
                            both("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,created_at,updated_at) VALUES('purpose','v1','done_no_buyer',2,?,?)",(STAMP,STAMP))
                            # Deadline fallback and independent receipt-count fallback.
                            assert prep(date(2026,12,4))["allowed"];checks+=1
                            both("UPDATE lanjing_generic_prewrite_reviews SET state='research' WHERE customer_id='purpose'")
                            both("INSERT INTO provider_call_audit(id,customer_id,task_name,prompt_version,provider_mode,skill_routing_version,status,started_at,receipt_source,receipt_id) VALUES('fixture-prewrite-5','purpose','discover_procurement_contacts_v1','fixture','codex','fixture','completed',?,'new_codex_execution','fixture-second-receipt')",(STAMP,))
                            assert prep(start)["allowed"];checks+=1
                            with prewrite_pool.transaction(read_only=True) as c:
                                assert c.execute("SELECT state FROM lanjing_generic_prewrite_reviews WHERE customer_id='purpose'").fetchone()[0]=="fallback_ready";checks+=1
                            with draft_pool.transaction(read_only=True) as c:
                                assert GENERIC.before_new_cold_draft(c,"purpose","info@purpose.example.invalid",today=date(2026,12,4),repository=RecoveryDraftPort(c))["allowed"];checks+=1
                            both("DELETE FROM crm_procurement_research WHERE customer_id='purpose'")
                            for sql in ("DELETE FROM lanjing_generic_prewrite_reviews","UPDATE lanjing_generic_prewrite_reviews SET started_at='2000-01-01'","UPDATE contacts SET is_do_not_send=0","UPDATE email_outbox SET status='cancelled'","UPDATE crm_contact_recovery_jobs SET state='completed'","UPDATE provider_call_audit SET status='completed'"):
                                try:
                                    with prewrite_pool.transaction() as c:c.execute(sql)
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Unexpected ledger permission "+sql)
                            with admin.transaction():admin.execute("REVOKE UPDATE(state) ON p3_prospect.lanjing_generic_prewrite_reviews FROM p3_qev_prewrite")
                            try:prepare_generic_isolated(prewrite_pool,jid,today=start)
                            except PermissionError:checks+=1
                            else:raise AssertionError("Missing ledger permission accepted")
                            with admin.transaction():admin.execute("GRANT UPDATE(state) ON p3_prospect.lanjing_generic_prewrite_reviews TO p3_qev_prewrite")
                        both("UPDATE contacts SET is_do_not_send=0 WHERE id='purpose-buyer'")
                        both("UPDATE crm_contact_recovery_jobs SET selected_contact_id='purpose-buyer' WHERE customer_id='purpose'")
                        # Nonzero real pending count, held drafts excluded,
                        # another employee consumes only company-mode capacity.
                        usage=BUDGET.pending_usage(local)
                        own_count=usage["owners"].get("usr_recovery_fixture",{}).get("email",0)
                        company_count=usage["company"]["email"]
                        both("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_capacity_fixture','capacity-fixture','Capacity fixture','sales')")
                        both("INSERT INTO customers(id,name,owner_user_id) VALUES('capacity-fixture','Capacity fixture','usr_capacity_fixture')")
                        both("INSERT INTO email_outbox(id,customer_id,status,approval_status,sales_owner_user_id) VALUES('capacity-mail','capacity-fixture','awaiting_approval','awaiting_approval','usr_capacity_fixture')")
                        for mode in ("per_account","company"):
                            capped=deepcopy(config);capped["modes"]["email"]=mode;capped["defaults"]["email"]=(own_count if mode=="per_account" else company_count)+1
                            with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(capped),))
                            with patch.object(LIMITS,"read",return_value=capped):
                                with draft_pool.transaction(read_only=True) as c:
                                    from approval_repository import PostgresApprovalRepository
                                    pg=BUDGET.check(c,"email",customer_id="purpose",repository=PostgresApprovalRepository(c))
                                    sq=BUDGET.check(local,"email",customer_id="purpose")
                                    assert pg==sq,(pg,sq);checks+=1
                                if mode=="company":reject("approval_cap_reached");checks+=1
                                else:assert admit()["admission_snapshot_passed"];checks+=1
                        both("UPDATE email_outbox SET review_held_at=? WHERE id='capacity-mail'",(STAMP,))
                        assert admit()["admission_snapshot_passed"];checks+=1
                        both("DELETE FROM email_outbox WHERE id='capacity-mail'")
                        # Leave synthetic customer and owner to cluster teardown; customer guard stays enabled.
                        for mode in ("per_account","company"):
                            capped=deepcopy(config);capped["modes"]["email"]=mode;capped["defaults"]["email"]=0
                            with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(capped),))
                            reject("approval_cap_reached");checks+=1
                        with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(config),))
                        assert admit()["admission_snapshot_passed"];checks+=1
                        with admin.transaction():
                            admin.execute("INSERT INTO p3_prospect.tasks(id,customer_id,status,task_type,is_send) VALUES('ready-dependency','ready','open','first_touch',0)")
                        reject("original_first_touch_dependency_not_ready",ids["ready"]);checks+=1
                        local.execute("INSERT INTO tasks(id,customer_id,status,task_type,is_send) VALUES('ready-dependency','ready','open','first_touch',0)");local.commit()
                        import prospect_first_touch_qev as QDEP
                        import customer_lifecycle_service as CLS
                        note="agent_source=prospect:fixture:initial\n"+QDEP.PREFIX+json.dumps({"state":"alternative","owner":"usr_recovery_fixture","email":addr("ready"),"contact_id":"ready-old","addresses":[addr("ready")]})
                        both("UPDATE tasks SET note=?,processing_state='deferred' WHERE id='ready-dependency'",(note,))
                        def safe_compare():
                            with draft_pool.transaction(read_only=True) as c:
                                port=RecoveryDraftPort(c)
                                t=port.procurement._lookup("post_existing_tasks","ready").fetchone()
                                customer=port.customer("ready")
                                pg=QDEP._safe(c,t,customer,repository=port)
                                sq=QDEP._safe(local,local.execute("SELECT * FROM tasks WHERE id='ready-dependency'").fetchone(),local.execute("SELECT * FROM customers WHERE id='ready'").fetchone())
                                assert pg==sq,(pg,sq)
                                assert CLS.automatic_outreach_guard(c,"ready",repository=port.lifecycle)==CLS.automatic_outreach_guard(local,"ready")
                                return pg
                        assert safe_compare();checks+=1
                        snap=admit(ids["ready"]);assert snap["original_task_id"]=="ready-dependency" and snap["original_task_note"]==note and not snap["ai_authorized"];checks+=1
                        for sql,undo in (
                            ("UPDATE tasks SET lease_until='2099-01-01' WHERE id='ready-dependency'","UPDATE tasks SET lease_until=NULL WHERE id='ready-dependency'"),
                            ("UPDATE tasks SET is_send=1 WHERE id='ready-dependency'","UPDATE tasks SET is_send=0 WHERE id='ready-dependency'"),
                            ("UPDATE customers SET status='暂停' WHERE id='ready'","UPDATE customers SET status='待背调' WHERE id='ready'"),
                            ("INSERT INTO tasks(id,customer_id,status,task_type,is_send) VALUES('duplicate-dependency','ready','open','first_touch',0)","DELETE FROM tasks WHERE id='duplicate-dependency'"),
                            ("INSERT INTO tasks(id,customer_id,status,task_type,is_send) VALUES('low-frequency-dependency','ready','open','low_frequency_review',0)","DELETE FROM tasks WHERE id='low-frequency-dependency'")):
                            both(sql);assert not safe_compare();checks+=1
                            reject("original_first_touch_dependency_not_ready",ids["ready"]);checks+=1
                            both(undo)
                        both("INSERT INTO task_gates(id,task_id,customer_id,gate_type,gate_source,entered_at,last_checked_at,created_at,updated_at) VALUES('ready-gate','ready-dependency','ready','no_valid_email','fixture',?,?,?,?)",(STAMP,STAMP,STAMP,STAMP))
                        assert not safe_compare();checks+=1
                        reject("original_first_touch_dependency_not_ready",ids["ready"]);checks+=1
                        both("DELETE FROM task_gates WHERE id='ready-gate'")
                        both("UPDATE tasks SET note=? WHERE id='ready-dependency'",(note+"\noperator hold",))
                        reject("original_first_touch_dependency_not_ready",ids["ready"]);checks+=1
                        both("UPDATE tasks SET note=? WHERE id='ready-dependency'",(note.replace(addr("ready"),"wrong@ready.example.invalid"),))
                        reject("original_first_touch_dependency_mismatch",ids["ready"]);checks+=1
                        both("UPDATE tasks SET note=? WHERE id='ready-dependency'",(note,))
                        assert admit(ids["ready"])["original_task_id"]=="ready-dependency";checks+=1
                        both("DELETE FROM tasks WHERE id='ready-dependency'")
                        assert admit(ids["ready"])["admission_snapshot_passed"];checks+=1
                        # Durable generation admission: no provider, no draft.
                        from concurrent.futures import ThreadPoolExecutor
                        from threading import Barrier
                        from contextlib import contextmanager
                        from postgres_runtime_pool import OutcomeUnknown
                        with open_runtime(postgres_root=root,postgres_role=claim_role,postgres_password=claim_password,postgres_schema_contract=contract,max_size=2) as claim_pool:
                            def claim(j=jid,tx=transport):
                                return claim_isolated(draft_pool,claim_pool,j,transport=tx,key=key)
                            def claim_reject(reason,j=jid,tx=transport):
                                try:claim(j,tx)
                                except (RuntimeError,PermissionError) as exc:assert reason in str(exc),(reason,str(exc))
                                else:raise AssertionError("Unexpected claim")
                            # Missing function privilege rejects before receipt.
                            with admin.transaction():admin.execute("REVOKE EXECUTE ON FUNCTION p3_prospect.lock_approval_runtime() FROM p3_qev_draft_claim")
                            n=len(calls);claim_reject("Missing recovery claim privileges");assert len(calls)==n;checks+=1
                            with admin.transaction():admin.execute("GRANT EXECUTE ON FUNCTION p3_prospect.lock_approval_runtime() TO p3_qev_draft_claim")
                            # Signed receipt is outside the write lock. A change
                            # during that request must invalidate the snapshot.
                            def changed(req):
                                result=handler(req)
                                with admin.transaction():admin.execute("UPDATE p3_prospect.email_account_signatures SET signature_text='Changed fixture signature' WHERE account_id='mail-fixture'")
                                return result
                            claim_reject("recovery_generation_snapshot_changed",tx=httpx.MockTransport(changed));checks+=1
                            with admin.transaction():
                                admin.execute("UPDATE p3_prospect.email_account_signatures SET signature_text='Fixture signature' WHERE account_id='mail-fixture'")
                                assert admin.execute("SELECT count(*) FROM p3_prospect.recovery_draft_claims").fetchone()[0]==0;checks+=1
                            # Real competing sessions: only one confirmed claim.
                            barrier=Barrier(2)
                            def compete():
                                barrier.wait(timeout=5)
                                try:return claim()
                                except RuntimeError as exc:return str(exc)
                            with ThreadPoolExecutor(max_workers=2) as ex:
                                results=[f.result(timeout=15) for f in (ex.submit(compete),ex.submit(compete))]
                            wins=[v for v in results if isinstance(v,dict)]
                            assert len(wins)==1 and "recovery_generation_claim_exists" in results;checks+=1
                            win=wins[0]
                            assert win["claim_committed"] and win["synthetic_generation_permitted"] and not win["ai_authorized"] and not win["created"];checks+=1
                            with claim_pool.transaction(read_only=True) as c:
                                stored=c.execute("SELECT claim_token,snapshot FROM recovery_draft_claims WHERE job_id=%s",(jid,)).fetchone()
                                assert stored[0]==win["claim_token"] and stored[1]["old_content_hash"]==win["old_content_hash"];checks+=1
                                assert c.execute("SELECT status,approval_status FROM email_outbox WHERE id='EML-purpose-clone'").fetchone()[:]==("awaiting_approval","awaiting_approval");checks+=1
                            n=len(calls);claim_reject("recovery_generation_claim_exists");assert len(calls)==n;checks+=1
                            for mode in ("per_account","company"):
                                capped=deepcopy(config);capped["modes"]["email"]=mode
                                capped["defaults"]["email"]=(own_count if mode=="per_account" else company_count)+1
                                with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(capped),))
                                claim_reject("recovery_generation_capacity_claimed",ids["ready"]);checks+=1
                            with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(config),))
                            # Simulate lost acknowledgement AFTER actual commit.
                            # The caller gets no token and a later attempt stops.
                            class LostAck:
                                @contextmanager
                                def transaction(self,*,read_only=False):
                                    with claim_pool.transaction(read_only=read_only) as c:yield c
                                    if not read_only:raise OutcomeUnknown("fixture lost commit acknowledgement")
                            with admin.transaction():
                                admin.execute("INSERT INTO p3_prospect.customers(id,name,domain,owner_user_id) VALUES('unknown-claim','Unknown fixture','unknown.example.invalid','usr_recovery_fixture')")
                                admin.execute("INSERT INTO p3_prospect.contacts(id,customer_id,email,name,role,source,verify_result,email_mx,verified_at) VALUES('unknown-alt','unknown-claim','buyer@unknown.example.invalid','Fixture Buyer','Purchasing Manager','fixture','通过',1,%s)",(STAMP,))
                                admin.execute("INSERT INTO p3_prospect.crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES('buyer@unknown.example.invalid','passed','valid',1,0,0,%s,%s,'2026-12-14 00:00:00')",(STAMP,STAMP))
                                admin.execute("INSERT INTO p3_prospect.contacts(id,customer_id,email,name) VALUES('unknown-old','unknown-claim','old@unknown.example.invalid','Old fixture')")
                                unknown_id=admin.execute("""INSERT INTO p3_prospect.crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,selected_contact_id,created_at,updated_at)
                                    VALUES('unknown-claim','usr_recovery_fixture','unknown-old','old@unknown.example.invalid',%s,'fixture_invalid','ready_for_draft','unknown-alt',%s,%s) RETURNING id""",(STAMP,STAMP,STAMP)).fetchone()[0]
                            try:claim_isolated(draft_pool,LostAck(),unknown_id,transport=transport,key=key)
                            except OutcomeUnknown:checks+=1
                            else:raise AssertionError("Unknown commit returned a permit")
                            claim_reject("recovery_generation_claim_exists",unknown_id);checks+=1
                            with claim_pool.transaction(read_only=True) as c:
                                assert c.execute("SELECT count(*) FROM recovery_draft_claims").fetchone()[0]==2;checks+=1
                            for sql in ("DELETE FROM recovery_draft_claims","UPDATE recovery_draft_claims SET claim_token='forged'","UPDATE email_outbox SET status='cancelled'","UPDATE crm_contact_recovery_jobs SET state='completed'","UPDATE approval_runtime_config SET configured=false","UPDATE tasks SET is_send=1"):
                                try:
                                    with claim_pool.transaction() as c:c.execute(sql)
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Unexpected claim privilege "+sql)
                        # Existing purpose old/new draft atomic transaction.
                        with open_runtime(postgres_root=root,postgres_role=swap_role,postgres_password=swap_password,postgres_schema_contract=contract,max_size=1) as swap_pool:
                            def swap(token=win["claim_token"]):
                                return swap_fixture(draft_pool,swap_pool,jid,token=token,new_id="EML-fixture-swap-new",transport=transport,key=key)
                            try:swap("wrong-token")
                            except RuntimeError as exc:assert str(exc)=="recovery_generation_claim_mismatch";checks+=1
                            else:raise AssertionError("Wrong token accepted")
                            with admin.transaction():
                                oldjob=dict(admin.execute("SELECT * FROM p3_prospect.crm_contact_recovery_jobs WHERE id=%s",(jid,)).fetchone())
                                oldtask=dict(admin.execute("SELECT * FROM p3_prospect.tasks WHERE id='purpose-task'").fetchone())
                                oldtrial=dict(admin.execute("SELECT * FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id='purpose'").fetchone())
                                oldmail=dict(admin.execute("SELECT * FROM p3_prospect.email_outbox WHERE id='EML-purpose-clone'").fetchone())
                            capped=deepcopy(config);capped["defaults"]["email"]=0
                            with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(capped),))
                            try:swap()
                            except RuntimeError as exc:assert str(exc)=="approval_cap_reached";checks+=1
                            else:raise AssertionError("Capacity changed after claim")
                            with admin.transaction():admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s",(Jsonb(config),))
                            response[:]=[200,{"ok":True,"external_id":"EML-purpose-clone","request_hash":None,"send_at_beijing":None,"status":"scheduled"}]
                            try:swap()
                            except RuntimeError as exc:assert str(exc)=="recovery_remote_queue_not_confirmed_absent";checks+=1
                            else:raise AssertionError("Remote job appeared after claim")
                            response[:]=[404,{"status":"not_found"}]
                            with admin.transaction():admin.execute("UPDATE p3_prospect.contacts SET is_do_not_send=1 WHERE id='purpose-buyer'")
                            try:swap()
                            except RuntimeError as exc:assert "no_longer_eligible" in str(exc);checks+=1
                            else:raise AssertionError("Contact restriction changed after claim")
                            with admin.transaction():admin.execute("UPDATE p3_prospect.contacts SET is_do_not_send=0 WHERE id='purpose-buyer'")
                            with admin.transaction():admin.execute("UPDATE p3_prospect.email_account_signatures SET signature_text='New fixture signature' WHERE account_id='mail-fixture'")
                            try:swap()
                            except RuntimeError as exc:assert str(exc)=="recovery_generation_snapshot_changed";checks+=1
                            else:raise AssertionError("Sender changed after claim")
                            with admin.transaction():admin.execute("UPDATE p3_prospect.email_account_signatures SET signature_text='Fixture signature' WHERE account_id='mail-fixture'")
                            with patch.object(R,"_transition",side_effect=RuntimeError("fixture late write failure")):
                                try:swap()
                                except RuntimeError as exc:assert str(exc)=="fixture late write failure";checks+=1
                                else:raise AssertionError("Partial transaction accepted")
                            with admin.transaction():
                                assert dict(admin.execute("SELECT * FROM p3_prospect.email_outbox WHERE id='EML-purpose-clone'").fetchone())==oldmail;checks+=1
                                assert dict(admin.execute("SELECT * FROM p3_prospect.tasks WHERE id='purpose-task'").fetchone())==oldtask;checks+=1
                                assert dict(admin.execute("SELECT * FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id='purpose'").fetchone())==oldtrial;checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE id='EML-fixture-swap-new'").fetchone();checks+=1
                                assert admin.execute("SELECT claim_token FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(jid,)).fetchone()[0]==win["claim_token"];checks+=1
                            # An independent writer, even one that does not use
                            # the application advisory locks, must win or lose
                            # the final fact fence atomically.
                            from postgres_writer_consistency import relations,acquire
                            with closing(PG.connect(root)) as other:
                                with other.transaction():
                                    other.execute("UPDATE p3_prospect.contacts SET name=name WHERE id='purpose-buyer'")
                                    try:swap()
                                    except errors.LockNotAvailable:checks+=1
                                    else:raise AssertionError("Uncommitted contact writer bypassed fence")
                                    assert other.execute("SELECT claim_token FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(jid,)).fetchone()[0]==win["claim_token"];checks+=1
                                    assert not other.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE id='EML-fixture-swap-new'").fetchone();checks+=1
                                # A failed multi-table lock releases even the
                                # locks obtained before the conflicting table.
                                with other.transaction():
                                    other.execute("LOCK TABLE p3_prospect.active_task_reservations IN ACCESS EXCLUSIVE MODE NOWAIT");checks+=1
                                with admin.transaction():
                                    admin.execute("REVOKE EXECUTE ON FUNCTION p3_prospect.lock_recovery_writer_facts() FROM "+swap_role)
                                try:swap()
                                except PermissionError:checks+=1
                                else:raise AssertionError("Missing fence privilege accepted")
                                with admin.transaction():
                                    admin.execute("GRANT EXECUTE ON FUNCTION p3_prospect.lock_recovery_writer_facts() TO "+swap_role)
                                # A read-only role cannot invoke the definer or
                                # acquire a broad lock directly.
                                for sql in ("SELECT p3_prospect.lock_recovery_writer_facts()","LOCK TABLE p3_prospect.contacts IN EXCLUSIVE MODE NOWAIT"):
                                    try:
                                        with draft_pool.transaction(read_only=True) as c:c.execute(sql)
                                    except (errors.InsufficientPrivilege,errors.ReadOnlySqlTransaction):checks+=1
                                    else:raise AssertionError("Read role obtained writer fence")
                                try:
                                    with swap_pool.transaction() as c:c.execute("UPDATE contacts SET name=name WHERE id='purpose-buyer'")
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Definer lock privilege leaked to application")
                                original_transition=R._transition
                                def verify_fence(conn,*args,**kwargs):
                                    nonlocal checks
                                    locked={r[0] for r in conn.execute("""SELECT c.relname FROM pg_catalog.pg_locks l
                                        JOIN pg_catalog.pg_class c ON c.oid=l.relation
                                        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                                        WHERE l.pid=pg_backend_pid() AND l.granted AND l.mode='ExclusiveLock' AND n.nspname=%s""",(SCHEMA,))}
                                    assert set(relations(conn,SCHEMA))<=locked;checks+=1
                                    with other.transaction():
                                        # Ordinary readers still see the prior
                                        # committed draft, not partial writes.
                                        assert other.execute("SELECT status FROM p3_prospect.email_outbox WHERE id='EML-purpose-clone'").fetchone()[0]==oldmail["status"];checks+=1
                                    for sql in (
                                        "UPDATE p3_prospect.contacts SET name=name WHERE id='purpose-buyer'",
                                        "INSERT INTO p3_prospect.email_inbound(id,customer_id) VALUES('fence-inbound','purpose')",
                                        "UPDATE p3_prospect.products SET name=name",
                                        "UPDATE p3_prospect.unified_contact_records SET name=name",
                                        "UPDATE p3_prospect.tasks SET note=note WHERE id='purpose-task'",
                                        "UPDATE p3_prospect.email_account_signatures SET signature_text=signature_text",
                                        "UPDATE p3_prospect.approval_runtime_config SET configured=configured",
                                        "UPDATE p3_prospect.display_id_counters SET n=n"):
                                        try:
                                            with other.transaction():
                                                other.execute("SET LOCAL lock_timeout='50ms'")
                                                other.execute(sql)
                                        except errors.LockNotAvailable:checks+=1
                                        else:raise AssertionError("Concurrent fact mutation bypassed fence: "+sql)
                                    return original_transition(conn,*args,**kwargs)
                                with patch.object(R,"_transition",side_effect=verify_fence):
                                    result=swap()
                                assert result["created"] and not result["approved"] and not result["sent"];checks+=1
                                with other.transaction():
                                    other.execute("LOCK TABLE p3_prospect.contacts IN EXCLUSIVE MODE NOWAIT");checks+=1
                            with admin.transaction():
                                assert admin.execute("SELECT status,approval_status,body_text FROM p3_prospect.email_outbox WHERE id='EML-purpose-clone'").fetchone()[:]==("cancelled","revoked",oldmail["body_text"]);checks+=1
                                new=dict(admin.execute("SELECT * FROM p3_prospect.email_outbox WHERE id='EML-fixture-swap-new'").fetchone())
                                assert new["status"]=="awaiting_approval" and new["contact_id"]=="purpose-buyer" and compute_content_hash(new)==new["content_hash"];checks+=1
                                assert admin.execute("SELECT contact_id,outbox_id FROM p3_prospect.crm_intake_trial_jobs WHERE customer_id='purpose'").fetchone()[:]==("purpose-buyer","EML-fixture-swap-new");checks+=1
                                assert admin.execute("SELECT processing_state,is_send,requires_approval FROM p3_prospect.tasks WHERE id='purpose-task'").fetchone()[:]==("awaiting_email_approval",0,1);checks+=1
                                assert admin.execute("SELECT state,new_email_id FROM p3_prospect.crm_contact_recovery_jobs WHERE id=%s",(jid,)).fetchone()[:]==("awaiting_approval","EML-fixture-swap-new");checks+=1
                                assert admin.execute("SELECT outbox_id FROM p3_prospect.active_task_reservations WHERE task_id='purpose-task'").fetchone()[0]=="EML-fixture-swap-new";checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(jid,)).fetchone();checks+=1
                                assert admin.execute("SELECT count(*) FROM p3_prospect.change_log WHERE entity_id='EML-fixture-swap-new' AND field='created'").fetchone()[0]==1;checks+=1
                            try:swap()
                            except RuntimeError:checks+=1
                            else:raise AssertionError("Completed swap repeated")
                            for sql in ("UPDATE contacts SET is_do_not_send=0","UPDATE email_outbox SET status='approved'","UPDATE email_outbox SET body_text='forged'","UPDATE personal_email_handoff_intents SET state='cancelled'","DELETE FROM change_log"):
                                try:
                                    with swap_pool.transaction() as c:
                                        n=c.execute(sql).rowcount
                                        if n==0:raise PermissionError("RLS denied")
                                except (errors.InsufficientPrivilege,PermissionError):checks+=1
                                else:raise AssertionError("Unexpected swap permission "+sql)
                            # Restore only the isolated fixture's original state
                            # for the pre-existing later source-revocation test.
                            # Preserve synthetic new draft and audits, cancel it.
                            with admin.transaction():
                                admin.execute("UPDATE p3_prospect.email_outbox SET status='cancelled',approval_status='revoked' WHERE id='EML-fixture-swap-new'")
                                admin.execute("UPDATE p3_prospect.email_outbox SET status=%s,approval_status=%s,updated_at=%s WHERE id='EML-purpose-clone'",(oldmail["status"],oldmail["approval_status"],oldmail["updated_at"]))
                                for table,record,keys,where in (
                                    ("tasks",oldtask,("processing_state","kind","is_send","requires_approval","next_worker_at","updated_at"),"id='purpose-task'"),
                                    ("crm_intake_trial_jobs",oldtrial,("contact_id","outbox_id","last_error","updated_at"),"customer_id='purpose'"),
                                    ("crm_contact_recovery_jobs",oldjob,("state","last_reason","next_worker_at","updated_at","selected_contact_id","new_email_id"),"customer_id='purpose'")):
                                    admin.execute("UPDATE p3_prospect."+table+" SET "+",".join(k+"=%s" for k in keys)+" WHERE "+where,tuple(record[k] for k in keys))
                        both("INSERT INTO tasks(id,customer_id,status,task_type,is_send,processing_state,note) VALUES('ready-dependency','ready','open','first_touch',0,'deferred',?)",(note,))
                        both("INSERT INTO events(id,customer_id,channel,direction,event_type,occurred_at_bj) VALUES('ready-reply','ready','email','inbound','reply',?)",(STAMP,))
                        assert not safe_compare();checks+=1
                        reject("original_first_touch_dependency_not_ready",ids["ready"]);checks+=1
                        # Preserve the synthetic inbound event and attribution until cluster teardown.
                        # Two additional clean synthetic customers, one with a
                        # real original QEV dependency, one with no task.
                        with admin.transaction():
                            for label in ("reuse-fixture","new-fixture","failed-fixture","provider-unknown","provider-quota","provider-paused","provider-audit-failure","provider-final-reject","provider-layer-reject","provider-fence-busy","provider-source-change"):
                                admin.execute("INSERT INTO p3_prospect.customers(id,name,domain,owner_user_id,tz) VALUES(%s,%s,%s,'usr_recovery_fixture','Asia/Shanghai')",(label,label,label+".example.invalid"))
                                admin.execute("INSERT INTO p3_prospect.contacts(id,customer_id,email,name,role,source,verify_result,email_mx,verified_at) VALUES(%s,%s,%s,'Fixture Buyer','Purchasing Manager','fixture','通过',1,%s)",(label+"-alt",label,addr(label,True),STAMP))
                                admin.execute("INSERT INTO p3_prospect.crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES(%s,'passed','valid',1,0,0,%s,%s,'2026-12-14 00:00:00')",(addr(label,True),STAMP,STAMP))
                                admin.execute("INSERT INTO p3_prospect.contacts(id,customer_id,email,name) VALUES(%s,%s,%s,'Old fixture')",(label+"-old",label,addr(label)))
                                ids[label]=admin.execute("""INSERT INTO p3_prospect.crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,selected_contact_id,created_at,updated_at)
                                    VALUES(%s,'usr_recovery_fixture',%s,%s,%s,'fixture_invalid','ready_for_draft',%s,%s,%s) RETURNING id""",(label,label+"-old",addr(label),STAMP,label+"-alt",STAMP,STAMP)).fetchone()[0]
                            reuse_note=note.replace(addr("ready"),addr("reuse-fixture")).replace("ready-old","reuse-fixture-old")
                            admin.execute("INSERT INTO p3_prospect.tasks(id,customer_id,status,task_type,is_send,processing_state,note) VALUES('reuse-original','reuse-fixture','open','first_touch',0,'deferred',%s)",(reuse_note,))
                        # Ordinary first-touch entry, independent of recovery jobs.
                        import email_generation_preflight as PRE
                        from postgres_commercial_context import prepare_new_first_touch_isolated
                        cid="ordinary-writer-fixture"
                        ct=cid+"-buyer"
                        email=addr(cid,True)
                        both("INSERT INTO customers(id,name,domain,owner_user_id,tz) VALUES(?,?,?,'usr_recovery_fixture','Asia/Shanghai')",(cid,cid,cid+".example.invalid"))
                        both("INSERT INTO contacts(id,customer_id,email,name,role,source,verify_result,email_mx,verified_at) VALUES(?,?,?,'Fixture Buyer','Purchasing Manager','fixture','通过',1,?)",(ct,cid,email,STAMP))
                        both("INSERT INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES(?,'passed','valid',1,0,0,?,?,'2026-12-14 00:00:00')",(email,STAMP,STAMP))
                        with patch.object(PRODUCT_ID,"PATH",identity_fixture),patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"),patch.dict(os.environ,{"CRM_QEV_REQUIRE_BEFORE_AI":"1"}):
                            def normal():
                                return prepare_new_first_touch_isolated(draft_pool,cid,owner="usr_recovery_fixture",contact=ct,as_of=STAMP,knowledge=knowledge)
                            def normal_block(reason):
                                try:normal()
                                except RuntimeError as exc:assert str(exc)==reason,(reason,str(exc))
                                else:raise AssertionError("Ordinary writer admitted "+reason)
                            def parity():
                                customer=dict(local.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
                                person=dict(local.execute("SELECT * FROM contacts WHERE id=?",(ct,)).fetchone())
                                sq=PRE.new_first_touch(local,customer,person)
                                with draft_pool.transaction(read_only=True) as c:
                                    pg=PRE.new_first_touch(c,customer,person,repository=RecoveryDraftPort(c))
                                assert pg==sq,(pg,sq)
                                return pg
                            assert parity()["allowed"];checks+=1
                            first=normal()
                            assert first["admission_snapshot_passed"] and not first["ai_authorized"] and not first["created"];checks+=1
                            assert normal()==first;checks+=1
                            with admin.transaction():
                                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_contact_recovery_jobs WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                            try:prepare_new_first_touch_isolated(draft_pool,cid,owner="usr_other",contact=ct,as_of=STAMP,knowledge=knowledge)
                            except PermissionError:checks+=1
                            else:raise AssertionError("Wrong owner admitted")
                            for sql,args,undo,undo_args,reason in (
                                ("UPDATE contacts SET is_do_not_send=1 WHERE id=?",(ct,),"UPDATE contacts SET is_do_not_send=0 WHERE id=?",(ct,),"pre_provider_contact_not_verified"),
                                ("UPDATE contacts SET email=? WHERE id=?",("sales@"+cid+".example.invalid",ct),"UPDATE contacts SET email=? WHERE id=?",(email,ct),"sales_referral_prohibited"),
                                ("UPDATE crm_qev_verifications SET verdict='invalid' WHERE email=?",(email,),"UPDATE crm_qev_verifications SET verdict='valid' WHERE email=?",(email,),"qev_blocked")):
                                both(sql,args)
                                decision=parity()
                                assert not decision["allowed"];checks+=1
                                normal_block(decision["blocked"]);checks+=1
                                both(undo,undo_args)
                            both("INSERT INTO email_outbox(id,customer_id,contact_id,to_addr,subject,body_text,status) VALUES('ordinary-existing',?,?,?,'Fixture','Fixture','awaiting_approval')",(cid,ct,email))
                            normal_block("pre_provider_existing_active_draft");checks+=1
                            both("UPDATE email_outbox SET status='failed',smtp_status='preflight_refused',delivery_status='blocked_before_smtp' WHERE id='ordinary-existing'")
                            assert parity()["allowed"];checks+=1
                            both("DELETE FROM email_outbox WHERE id='ordinary-existing'")
                            with admin.transaction():
                                admin.execute("DELETE FROM p3_prospect.crm_qev_verifications WHERE email=%s",(email,))
                            normal_block("qev_verification_pending");checks+=1
                            with admin.transaction():
                                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_qev_verifications WHERE email=%s",(email,)).fetchone();checks+=1
                                admin.execute("INSERT INTO p3_prospect.crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES(%s,'passed','valid',1,0,0,%s,%s,'2026-12-14 00:00:00')",(email,STAMP,STAMP))
                                from provider_audit_repository import ProviderAuditRepository
                                import provider_efficiency_guard as EFF
                                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                                EFF.mark(admin,cid,first["copy_context_digest"],"provider_copy_rejected",reason="fixture",task_name="generate_initial_outreach_v1:central_copy_gate",repository=ProviderAuditRepository(admin,dialect="postgresql"))
                            normal_block("provider_copy_rejected_cached");checks+=1
                            with admin.transaction():
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                admin.execute("DELETE FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid,))
                        # Claim an actual original V3 task, with source-linked
                        # buyer and business evidence, not a recovery job.
                        from postgres_ordinary_first_touch_claim import claim_isolated as ordinary_claim
                        import prospect_first_touch_v3 as FT
                        import prospect_post_promotion_v3 as POST
                        candidate="ordinary-prospect"
                        tid="ordinary-first-task"
                        both("UPDATE customers SET name='Fixture Polymers Ltd',country='India',source_primary='Prospect Discovery',source_ref=? WHERE id=?",(candidate,cid))
                        both("INSERT INTO prospect_candidates(id,company_name,domain,country,country_validation_status,buyer_fit,crm_customer_id,discovery_status) VALUES(?,'Fixture Polymers Ltd',?,'India','confirmed','target_buyer',?,'promoted_to_crm')",(candidate,cid+".example.invalid",cid))
                        both("UPDATE contacts SET name=NULL,role='Purchasing Department',source=?,verify_note=?,notes=? WHERE id=?",("External Agent API:public_procurement_research:https://"+cid+".example.invalid/contact","公开名录采购部门邮箱MX技术通过","证据等级：已读取源页面；"+email,ct))
                        page="We manufacture color masterbatches for the plastics industry. Our products are used by packaging film manufacturers and injection moulding companies."
                        both("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at) VALUES('ordinary-business-page',?,'website_page',?,?,?)",(candidate,"https://"+cid+".example.invalid/products",page,STAMP))
                        tasknote="agent_source=prospect:"+candidate+":initial\nagent_channel=email"
                        both("INSERT INTO tasks(id,customer_id,status,task_type,is_send,processing_state,note,updated_at) VALUES(?,?,'open','first_touch',1,'idle',?,?)",(tid,cid,tasknote,STAMP))
                        import provider_profiles as ORD_PROFILES
                        import email_ai_provider as AIP

                        ordinary_settings=root/"ordinary_provider_settings.json"
                        ordinary_external=ORD_PROFILES.save(ordinary_settings,{"name":"Ordinary fixture","model":"fixture-model","base_url":"https://example.invalid/v1","api_key":"synthetic-key"})
                        ORD_PROFILES.configure_task_routes(ordinary_settings,{"simple":[ordinary_external],"reasoning":["codex",ordinary_external]},True)
                        from contextlib import ExitStack
                        with ExitStack() as ordinary_stack:
                            for k,v in (("RUNTIME_SETTINGS_PATH",ordinary_settings),("MODE","codex"),("MODEL","fixture-model"),("CODEX_CWD",str(root))):
                                ordinary_stack.enter_context(patch.object(AIP,k,v))
                            ordinary_stack.enter_context(patch.object(AIP,"resolve_codex_bin",return_value="/nonexistent/fixture-codex"))
                            ordinary_stack.enter_context(patch.object(PRODUCT_ID,"PATH",identity_fixture))
                            ordinary_stack.enter_context(patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"))
                            ordinary_stack.enter_context(patch.dict(os.environ,{"CRM_QEV_REQUIRE_BEFORE_AI":"1","CRM_PROSPECT_POST_PROMOTION_V3":"1"}))
                            ordinary_pool=ordinary_stack.enter_context(open_runtime(postgres_root=root,postgres_role=claim_role,postgres_password=claim_password,postgres_schema_contract=contract,max_size=2))
                            dep_pool=ordinary_stack.enter_context(open_runtime(postgres_root=root,postgres_role=DEP_ROLE,postgres_password=dep_password,postgres_schema_contract=contract,max_size=1))
                            dep_note=tasknote+"\n"+QDEP.PREFIX+json.dumps({"state":"waiting","reason":"qev_verification_pending","owner":"usr_recovery_fixture","contact_id":ct,"email":email,"addresses":[email]},sort_keys=True)
                            both("UPDATE tasks SET note=?,is_send=0,processing_state='deferred' WHERE id=?",(dep_note,tid))
                            def dependency_run():
                                return dep_reconcile(dep_pool,configured_path=root/"qev-dependency-intents",only_customer=cid)
                            # Operator note and owner mismatch are not automatically resumed.
                            both("UPDATE tasks SET note=? WHERE id=?",(dep_note+"\noperator hold",tid))
                            assert dependency_run()=={};checks+=1
                            both("UPDATE tasks SET note=? WHERE id=?",(dep_note.replace("usr_recovery_fixture","usr_other"),tid))
                            assert dependency_run()=={};checks+=1
                            both("UPDATE tasks SET note=? WHERE id=?",(dep_note,tid))
                            with patch.object(QDEP,"now_str",return_value=STAMP):
                                dep_result=dependency_run()
                                # The actual original contact is already Valid; this
                                # transition must match the original SQLite policy.
                                sq_result=QDEP.reconcile(local)
                                local.commit()
                            assert dep_result=={"resumed":1},dep_result;checks+=1
                            assert sq_result.get("resumed",0)>=1,sq_result;checks+=1
                            with admin.transaction():
                                row=admin.execute("SELECT note,processing_state,is_send,requires_approval FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()
                                assert tuple(row[1:])==("idle",1,1) and QDEP.dependency({"note":row[0]})["reason"]=="exact_address_verified";checks+=1
                                assert row[0]==local.execute("SELECT note FROM tasks WHERE id=?",(tid,)).fetchone()[0];checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                            assert dependency_run()=={};checks+=1
                            # Synthetic Invalid and uncertain dependency fixtures.
                            both("UPDATE tasks SET note=?,is_send=0,processing_state='deferred' WHERE id=?",(dep_note,tid))
                            both("UPDATE crm_qev_verifications SET status='blocked',verdict='invalid' WHERE email=?",(email,))
                            assert dependency_run()=={"alternative":1};checks+=1
                            with admin.transaction():
                                row=admin.execute("SELECT note,is_send FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()
                                assert row[1]==0 and QDEP.active({"note":row[0]})["reason"]=="qev_invalid_existing_recovery";checks+=1
                            assert dependency_run()=={};checks+=1
                            both("UPDATE crm_qev_verifications SET status='uncertain',verdict='unknown' WHERE email=?",(email,))
                            both("UPDATE tasks SET note=?,is_send=0,processing_state='deferred' WHERE id=?",(dep_note,tid))
                            import lanjing_procurement_contact_research_service as PCR
                            both("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,created_at,updated_at) VALUES(?,?,'done',2,?,?)",(cid,PCR.VERSION,STAMP,STAMP))
                            assert dependency_run()=={"review":1};checks+=1
                            with admin.transaction():
                                row=admin.execute("SELECT status,attempt_count,next_due_at FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(cid,)).fetchone()
                                assert tuple(row[:2])==("deferred",2) and row[2];checks+=1
                                row=admin.execute("SELECT note,is_send,processing_state FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()
                                assert tuple(row[1:])==(0,"needs_human") and QDEP.active({"note":row[0]})["alternative_requested"];checks+=1
                            assert dependency_run()=={};checks+=1
                            both("DELETE FROM crm_procurement_research WHERE customer_id=?",(cid,))
                            both("UPDATE crm_qev_verifications SET status='passed',verdict='valid' WHERE email=?",(email,))
                            both("UPDATE tasks SET is_send=1,processing_state='idle' WHERE id=?",(tid,))
                            # Legacy automatic prewrite review, not an operator hold.
                            legacy_note=tasknote+"\nv3_first_touch_result=pre_provider_admission"
                            human_note="agent_source=prospect:"+candidate+":initial-blocked\n原因：better_contact_requires_review\n这不是发送授权。处理完缺口后再由 Agent 重新准备待审批草稿。"
                            both("UPDATE tasks SET note=?,is_send=0,processing_state='needs_human' WHERE id=?",(legacy_note,tid))
                            both("INSERT INTO tasks(id,customer_id,status,task_type,is_send,note,created_at) VALUES('dependency-legacy-human',?,'open','human_review',0,?,?)",(cid,human_note,"2099-01-01 00:00:00"))
                            def legacy_run():
                                return dep_reconcile(dep_pool,configured_path=root/"qev-dependency-intents",only_customer=cid,legacy=True)
                            both("UPDATE tasks SET note=? WHERE id='dependency-legacy-human'",(human_note+"\noperator hold",))
                            assert legacy_run()=={"restored":0,"waiting":0};checks+=1
                            both("UPDATE tasks SET note=? WHERE id='dependency-legacy-human'",(human_note,))
                            assert legacy_run()=={"restored":1,"waiting":0};checks+=1
                            assert QDEP.reconcile_legacy_contact_review(local)["restored"]>=1;local.commit();checks+=1
                            with admin.transaction():
                                assert admin.execute("SELECT status FROM p3_prospect.tasks WHERE id='dependency-legacy-human'").fetchone()[0]=="closed";checks+=1
                                row=admin.execute("SELECT note,is_send FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()
                                assert row[1]==1 and QDEP.dependency({"note":row[0]})["reason"]=="legacy_contact_review_canonical_route_ready";checks+=1
                            assert legacy_run()=={"restored":0,"waiting":0};checks+=1
                            both("DELETE FROM tasks WHERE id='dependency-legacy-human'")
                            # Restore the original ordinary writer fixture note
                            # only; the next real claim exercises the same task.
                            both("UPDATE tasks SET note=?,updated_at=? WHERE id=?",(tasknote,STAMP,tid))
                            def ordinary(limits=None):
                                return ordinary_claim(ordinary_pool,tid,owner="usr_recovery_fixture",knowledge=knowledge,approval_limits=limits)
                            def blocked(reason):
                                try:ordinary()
                                except RuntimeError as exc:assert str(exc)==reason,(reason,str(exc))
                                else:raise AssertionError("Ordinary claim accepted "+reason)
                            with draft_pool.transaction(read_only=True) as c:
                                pg=FT.state(c,cid,task_id=tid,repository=RecoveryDraftPort(c))
                                sq=FT.state(local,cid,task_id=tid)
                                assert pg==sq and pg["eligible"],(pg,sq);checks+=1
                            both("UPDATE tasks SET lease_until='2099-01-01 00:00:00' WHERE id=?",(tid,))
                            blocked("leased");checks+=1
                            both("UPDATE tasks SET lease_until=NULL WHERE id=?",(tid,))
                            both("UPDATE prospect_evidence SET raw_text='Unrelated fixture' WHERE id='ordinary-business-page'")
                            blocked("business_evidence_review");checks+=1
                            both("UPDATE prospect_evidence SET raw_text=? WHERE id='ordinary-business-page'",(page,))
                            both("UPDATE tasks SET note=? WHERE id=?",(tasknote.replace("agent_channel=email","agent_channel=whatsapp"),tid))
                            blocked("unsupported_first_touch_channel");checks+=1
                            both("UPDATE tasks SET note=? WHERE id=?",(tasknote,tid))
                            try:ordinary_claim(ordinary_pool,tid,owner="usr_other",knowledge=knowledge)
                            except PermissionError:checks+=1
                            else:raise AssertionError("Wrong owner claimed")
                            # Existing recovery claims occupy the same account
                            # capacity, not a second independent allowance.
                            from postgres_recovery_draft_claim import occupied_claims,customer_claimed
                            with ordinary_pool.transaction(read_only=True) as c:
                                occupied=occupied_claims(c,"per_account","usr_recovery_fixture")
                                assert occupied>0;checks+=1
                                budget=BUDGET.check(c,"email",customer_id=cid,repository=PostgresApprovalRepository(c))
                            with admin.transaction():
                                original_config=admin.execute("SELECT payload FROM p3_prospect.approval_runtime_config WHERE id=1").fetchone()[0]
                                tight=deepcopy(original_config)
                                tight["defaults"]["email"]=budget["counts"]["email"]+occupied
                                admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(tight),))
                            blocked("first_touch_generation_capacity_claimed");checks+=1
                            with admin.transaction():
                                admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(original_config),))
                            reserve={"reserve_total":0,"reserve_email":original_config["defaults"]["email"]-budget["counts"]["email"]-occupied}
                            try:ordinary(reserve)
                            except RuntimeError as exc:assert str(exc)=="approval_capacity_reserved";checks+=1
                            else:raise AssertionError("Competing claims bypassed acquisition reserve")
                            # Rollback after the actual running-state transition
                            # must remove both task change and durable token.
                            original_transition=FT.claim_transition
                            def fail_after_transition(*args,**kwargs):
                                assert original_transition(*args,**kwargs)==1
                                raise RuntimeError("fixture_after_claim")
                            with patch.object(FT,"claim_transition",fail_after_transition):
                                blocked("fixture_after_claim");checks+=1
                            with admin.transaction():
                                assert admin.execute("SELECT processing_state FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()[0]=="idle";checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                            from concurrent.futures import ThreadPoolExecutor
                            def race():
                                try:return ordinary()
                                except RuntimeError as exc:return str(exc)
                                except errors.LockNotAvailable:return "lock_busy"
                            with ThreadPoolExecutor(max_workers=2) as executor:
                                results=list(executor.map(lambda _:race(),range(2)))
                            winners=[x for x in results if isinstance(x,dict)]
                            assert len(winners)==1,results;checks+=1
                            win=winners[0]
                            assert win["claim_committed"] and not win["ai_authorized"] and not win["created"];checks+=1
                            assert win["contact_id"]==ct and win["candidate_id"]==candidate;checks+=1
                            blocked("first_touch_generation_claim_exists");checks+=1
                            with ordinary_pool.transaction(read_only=True) as c:
                                assert customer_claimed(c,cid) and occupied_claims(c,"per_account","usr_recovery_fixture")==occupied+1;checks+=1
                            with admin.transaction():
                                assert admin.execute("SELECT processing_state FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()[0]=="prospect_draft_running";checks+=1
                                stored=admin.execute("SELECT claim_token,snapshot FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone()
                                assert stored[0]==win["claim_token"] and stored[1]["context_hash"]==win["context_hash"];checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_contact_recovery_jobs WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                            for sql in ("DELETE FROM ordinary_first_touch_claims","UPDATE ordinary_first_touch_claims SET claim_token='forged'","UPDATE tasks SET processing_state='idle'"):
                                try:
                                    with ordinary_pool.transaction() as c:c.execute(sql)
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Claim role could rewrite committed task/permit")
                            from postgres_ordinary_first_touch_writer import write_isolated,inspect_outcome
                            import agent_work_service as AWS

                            from postgres_recovery_provider import Fixture
                            import postgres_recovery_final_review as FINAL
                            ordinary_calls=[]
                            ordinary_mode=["ok"]
                            def ordinary_response(request):
                                ordinary_calls.append(request.url.path)
                                if ordinary_mode[0]=="unknown":return httpx.Response(503)
                                if ordinary_mode[0]=="quota":return httpx.Response(429)
                                if ordinary_mode[0]=="capacity_race":
                                    with closing(PG.connect(root)) as observer:
                                        with observer.transaction():
                                            observer.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(tight),))
                                with publication_lock(root,exclusive=True):pass
                                with closing(PG.connect(root)) as observer:
                                    with observer.transaction():observer.execute("LOCK TABLE p3_prospect.contacts IN EXCLUSIVE MODE NOWAIT")
                                result={"summary":"Synthetic","draft_strategy":"direct","personalization_basis":[],"focus_products":[],
                                    "suggested_subject":"Additive supply","suggested_body":"Hello Fixture Buyer, we supply polymer additives.",
                                    "suggested_message":"","confidence":0.1 if ordinary_mode[0]=="reject" else 0.9,"risk_flags":[]}
                                if AIP.RESEARCH_POLICY.enabled("generate_initial_outreach_v1"):
                                    result["research"]={"status":"not_needed","strategy":"fixture","sources":[],"conflicts":[],"limitations":[],
                                        "writing_decision":{"objective":"introduction","selected_products":[],"evidence_basis":[],"actual_risks":[]}}
                                return httpx.Response(200,json=result)
                            with open_runtime(postgres_root=root,postgres_role=AUDIT_ROLE,postgres_password=audit_password,postgres_schema_contract=contract,max_size=1) as ap,open_runtime(postgres_root=root,postgres_role=swap_role,postgres_password=swap_password,postgres_schema_contract=contract,max_size=1) as sw,patch.object(db,"get_conn",side_effect=AssertionError("SQLite Provider fallback")):
                                fixture=Fixture(root,ap,httpx.MockTransport(ordinary_response))
                                def invoke(token=win["claim_token"]):
                                    return write_isolated(draft_pool,sw,tid,token=token,knowledge=knowledge,provider_fixture=fixture)
                                try:invoke("wrong-token")
                                except RuntimeError as exc:assert str(exc)=="ordinary_generation_claim_mismatch";checks+=1
                                else:raise AssertionError("Wrong token accepted")
                                assert not ordinary_calls;checks+=1
                                both("UPDATE tasks SET note=? WHERE id=?",(tasknote+" changed",tid))
                                try:invoke()
                                except RuntimeError as exc:assert str(exc)=="ordinary_task_changed";checks+=1
                                else:raise AssertionError("Changed task admitted")
                                assert not ordinary_calls;checks+=1
                                both("UPDATE tasks SET note=? WHERE id=?",(tasknote,tid))
                                with admin.transaction():
                                    before_counter=admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='email_outbox'").fetchone()[0]
                                    before_task_counter=admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='tasks'").fetchone()[0]
                                with admin.transaction():
                                    admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(tight),))
                                try:invoke()
                                except RuntimeError as exc:assert str(exc)=="first_touch_generation_capacity_claimed";checks+=1
                                else:raise AssertionError("Capacity loss before Provider ignored")
                                assert not ordinary_calls;checks+=1
                                with admin.transaction():
                                    admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(original_config),))
                                ordinary_mode[0]="capacity_race"
                                try:invoke()
                                except RuntimeError as exc:assert str(exc)=="first_touch_generation_capacity_claimed";checks+=1
                                else:raise AssertionError("Capacity loss after Provider ignored")
                                assert len(ordinary_calls)==1;checks+=1
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    admin.execute("UPDATE p3_prospect.approval_runtime_config SET payload=%s WHERE id=1",(Jsonb(original_config),))
                                ordinary_mode[0]="ok"
                                def fail_review(*args,**kwargs):raise RuntimeError("fixture_after_insert")
                                with patch.object(FINAL,"review",side_effect=fail_review):
                                    try:invoke()
                                    except RuntimeError as exc:assert str(exc)=="fixture_after_insert",str(exc);checks+=1
                                    else:raise AssertionError("Injected final review failure not raised")
                                assert len(ordinary_calls)==1,ordinary_calls;checks+=1
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                    assert admin.execute("SELECT processing_state FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()[0]=="prospect_draft_running";checks+=1
                                    assert admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                assert inspect_outcome(sw,tid,token=win["claim_token"])=={"outcome":"claim_present_requires_reconciliation","retry_allowed":False};checks+=1
                                out=invoke()
                                assert out["created"] and not out["approved"] and not out["scheduled"] and not out["sent"];checks+=1
                                assert len(ordinary_calls)==1;checks+=1
                                with admin.transaction():
                                    mail=admin.execute("SELECT status,approval_status,ai_provider,task_id,contact_id,ai_metadata_json FROM p3_prospect.email_outbox WHERE id=%s",(out["outbox_id"],)).fetchone()
                                    assert tuple(mail[:5])==("awaiting_approval","awaiting_approval","fixture",tid,ct);checks+=1
                                    assert json.loads(mail[5])["synthetic_provider_receipt"]["synthetic_fixture"];checks+=1
                                    assert admin.execute("SELECT processing_state FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()[0]=="awaiting_approval";checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                assert inspect_outcome(sw,tid,token=win["claim_token"])=={"outcome":"committed","outbox_id":out["outbox_id"],"retry_allowed":False};checks+=1
                                assert inspect_outcome(sw,tid,token="wrong-token")=={"outcome":"unresolved","retry_allowed":False};checks+=1
                                try:invoke()
                                except RuntimeError as exc:assert str(exc)=="ordinary_generation_claim_mismatch";checks+=1
                                else:raise AssertionError("Completed ordinary claim replayed")
                                assert len(ordinary_calls)==1;checks+=1
                                # A separate claim after fixture-only reset:
                                # an uncertain Provider outcome is never replayed.
                                with admin.transaction():
                                    admin.execute("DELETE FROM p3_prospect.email_outbox WHERE id=%s",(out["outbox_id"],))
                                    admin.execute("UPDATE p3_prospect.tasks SET processing_state='idle',updated_at=%s WHERE id=%s",(STAMP,tid))
                                # Change actual model evidence so this is not
                                # the already completed logical Provider input.
                                both("UPDATE customers SET name='Fixture Alternate Polymers Ltd' WHERE id=?",(cid,))
                                both("UPDATE prospect_candidates SET company_name='Fixture Alternate Polymers Ltd' WHERE id=?",(candidate,))
                                reject_permit=ordinary()
                                ordinary_mode[0]="reject"
                                start=len(ordinary_calls)
                                with patch.object(AWS,"_persist_initial_ai_alert",side_effect=RuntimeError("fixture_rejection_notice_failure")):
                                    try:invoke(reject_permit["claim_token"])
                                    except RuntimeError as exc:assert str(exc)=="fixture_rejection_notice_failure";checks+=1
                                    else:raise AssertionError("Partial rejection settlement accepted")
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                    assert admin.execute("SELECT processing_state FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()[0]=="prospect_draft_running";checks+=1
                                    assert admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                from postgres_initial_human_gate import InitialHumanGatePort
                                insert_original=InitialHumanGatePort.insert_task
                                def fail_after_human_insert(self,fields):
                                    insert_original(self,fields)
                                    raise RuntimeError("fixture_human_gate_write_failure")
                                with patch.object(InitialHumanGatePort,"insert_task",fail_after_human_insert):
                                    try:invoke(reject_permit["claim_token"])
                                    except RuntimeError as exc:assert str(exc)=="fixture_human_gate_write_failure";checks+=1
                                    else:raise AssertionError("Partial human gate settlement accepted")
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.tasks WHERE customer_id=%s AND task_type='human_review'",(cid,)).fetchone();checks+=1
                                    assert admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    assert admin.execute("SELECT n FROM p3_prospect.display_id_counters WHERE entity='tasks'").fetchone()[0]==before_task_counter;checks+=1
                                result=invoke(reject_permit["claim_token"])
                                assert result["state"]=="needs_human" and result["claim_released"] and not result["created"];checks+=1
                                assert len(ordinary_calls)==start+1;checks+=1
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    task=admin.execute("SELECT processing_state,note FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()
                                    assert task[0]=="needs_human" and task[1].endswith("v3_first_touch_result=safety_block");checks+=1
                                    assert admin.execute("SELECT last_outcome,rejected_count FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid,)).fetchone()[:]==("provider_copy_rejected",1);checks+=1
                                    assert admin.execute("SELECT kind FROM p3_prospect.crm_notifications WHERE dedupe_key=%s",("agent-initial-ai:"+candidate,)).fetchone()[0]=="agent_ai_safety_block";checks+=1
                                    human=admin.execute("SELECT id,task_type,is_send,requires_approval,auto_policy,worker_state,note FROM p3_prospect.tasks WHERE customer_id=%s AND note LIKE %s",(cid,"%agent_source=prospect:"+candidate+":initial-blocked%")).fetchall()
                                    assert len(human)==1;checks+=1
                                    human_tid=human[0][0]
                                    assert tuple(human[0][1:6])==("human_review",0,1,"human_review","pending");checks+=1
                                    assert "置信度过低" in human[0][6];checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.task_gates WHERE task_id=%s",(human_tid,)).fetchone();checks+=1

                                    admin.execute("UPDATE p3_prospect.tasks SET processing_state='idle',updated_at=%s,note=%s WHERE id=%s",(STAMP,tasknote,tid))
                                # Exercise original gate upsert and same-marker reuse.
                                with sw.transaction() as c:
                                    from postgres_writer_consistency import acquire
                                    acquire(c)
                                    port=InitialHumanGatePort(c)
                                    same=AWS._ensure_human_gate_task(c,cid,candidate,"AI 首轮开发文案需要人工复核：置信度过低",repository=port)
                                    assert same==human_tid;checks+=1
                                    same=AWS._ensure_human_gate_task(c,cid,candidate,"provider_failure",repository=port)
                                    assert same==human_tid;checks+=1
                                    first_gate=dict(port.open_gate(human_tid))
                                    assert first_gate["gate_type"]=="provider_failure" and first_gate["attempt_count"]==0;checks+=1
                                    same=AWS._ensure_human_gate_task(c,cid,candidate,"provider unavailable",repository=port)
                                    assert same==human_tid and port.open_gate(human_tid)["id"]==first_gate["id"];checks+=1
                                    same=AWS._ensure_human_gate_task(c,cid,candidate,"no contact",repository=port)
                                    assert same==human_tid and port.open_gate(human_tid)["gate_type"]=="no_contact";checks+=1
                                    assert port.gate_row(first_gate["id"])["status"]=="superseded";checks+=1
                                with admin.transaction():
                                    admin.execute("DELETE FROM p3_prospect.task_gates WHERE task_id=%s",(human_tid,))
                                    admin.execute("DELETE FROM p3_prospect.tasks WHERE id=%s",(human_tid,))
                                    admin.execute("UPDATE p3_prospect.display_id_counters SET n=%s WHERE entity='tasks'",(before_task_counter,))
                                both("UPDATE customers SET name='Fixture Unknown Polymers Ltd' WHERE id=?",(cid,))
                                both("UPDATE prospect_candidates SET company_name='Fixture Unknown Polymers Ltd' WHERE id=?",(candidate,))
                                unknown_permit=ordinary()
                                ordinary_mode[0]="unknown"
                                start=len(ordinary_calls)
                                for _ in range(2):
                                    try:invoke(unknown_permit["claim_token"])
                                    except Exception:pass
                                    else:raise AssertionError("Unknown Provider outcome accepted")
                                    assert len(ordinary_calls)==start+1;checks+=1
                                assert inspect_outcome(sw,tid,token=unknown_permit["claim_token"])=={"outcome":"claim_present_requires_reconciliation","retry_allowed":False};checks+=1
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    admin.execute("DELETE FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,))
                                    admin.execute("UPDATE p3_prospect.tasks SET processing_state='idle',updated_at=%s,note=%s WHERE id=%s",(STAMP,tasknote,tid))
                                both("UPDATE customers SET name='Fixture Quota Polymers Ltd' WHERE id=?",(cid,))
                                both("UPDATE prospect_candidates SET company_name='Fixture Quota Polymers Ltd' WHERE id=?",(candidate,))
                                quota_permit=ordinary()
                                ordinary_mode[0]="quota"
                                start=len(ordinary_calls)
                                quota_result=invoke(quota_permit["claim_token"])
                                assert quota_result["state"]=="idle" and quota_result["blocked"]=="provider_quota_wait" and quota_result["claim_released"];checks+=1
                                assert len(ordinary_calls)>start;checks+=1
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.ordinary_first_touch_claims WHERE task_id=%s",(tid,)).fetchone();checks+=1
                                    assert admin.execute("SELECT processing_state,note FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone()[1].endswith("v3_first_touch_result=provider_quota_wait");checks+=1
                                # Native circuit is shared by settings in the same
                                # private root. Reset only this test fixture state.
                                assert AIP.EFFICIENCY.circuit_state(ordinary_settings)["paused"];checks+=1
                                AIP.EFFICIENCY.state_path(ordinary_settings).unlink()
                            # Isolated fixture teardown only, restore the ID counter
                            # for existing independent historical-ID assertions.
                            with admin.transaction():
                                admin.execute("DELETE FROM p3_prospect.email_outbox WHERE id=%s",(out["outbox_id"],))
                                admin.execute("DELETE FROM p3_prospect.tasks WHERE id=%s",(tid,))
                                admin.execute("UPDATE p3_prospect.display_id_counters SET n=%s WHERE entity='email_outbox'",(before_counter,))
                        with open_runtime(postgres_root=root,postgres_role=claim_role,postgres_password=claim_password,postgres_schema_contract=contract,max_size=1) as claim_pool,open_runtime(postgres_root=root,postgres_role=swap_role,postgres_password=swap_password,postgres_schema_contract=contract,max_size=1) as swap_pool:
                            assert inspect_fixture_outcome(swap_pool,unknown_id)=={"outcome":"claim_present_requires_reconciliation","retry_allowed":False};checks+=1
                            # Original Provider completion audit, not a fabricated
                            # real receipt. Verify strict engine selection and atomic
                            # audit+metrics persistence using a separate login.
                            import email_ai_provider as AIP
                            meta={"audit_id":"PCA-RECOVERY-FIXTURE","task_name":"generate_initial_outreach_v1",
                                  "prompt_version":"fixture","provider_mode":"fixture","model":"fixture",
                                  "refs":{"customer_id":"reuse-fixture"},"receipt_source":"synthetic_fixture",
                                  "started_at":STAMP,"context_metrics":{"total_input_bytes":120,"skill_excerpt_bytes":20,"context_json_bytes":100}}
                            with patch.object(db,"get_conn",side_effect=AssertionError("SQLite audit fallback")):
                                try:AIP.require_provider_enabled()
                                except AIP.EmailAIError as exc:assert "not yet enabled" in str(exc);checks+=1
                                else:raise AssertionError("Paid Provider allowed before runtime completion")
                                try:AIP._finish_provider_audit({},meta)
                                except RuntimeError as exc:assert "scope required" in str(exc);checks+=1
                                else:raise AssertionError("Missing audit scope accepted")
                                with open_runtime(postgres_root=root,postgres_role=AUDIT_ROLE,postgres_password=audit_password,postgres_schema_contract=contract,max_size=1) as audit_pool:
                                    with audit_scope(audit_pool):
                                        actual=AIP._finish_provider_audit({},meta)
                                        assert actual["_provider_audit"]["audit_persisted"] and actual["_provider_audit"]["result_receipt_id"] is None;checks+=1
                                        from provider_audit_repository import ProviderAuditRepository
                                        with patch.object(ProviderAuditRepository,"save_metrics",side_effect=RuntimeError("fixture metrics write failure")):
                                            try:AIP._finish_provider_audit({},{**meta,"audit_id":"PCA-RECOVERY-ROLLBACK"})
                                            except RuntimeError as exc:assert str(exc)=="fixture metrics write failure";checks+=1
                                            else:raise AssertionError("Partial audit accepted")
                                    with audit_pool.transaction(read_only=True) as c:
                                        assert c.execute("SELECT receipt_source FROM provider_call_audit WHERE id=%s",(meta["audit_id"],)).fetchone()[0]=="synthetic_fixture";checks+=1
                                        assert c.execute("SELECT input_bytes FROM provider_prompt_context_audit WHERE audit_id=%s",(meta["audit_id"],)).fetchone()[0]==120;checks+=1
                                        assert not c.execute("SELECT 1 FROM provider_call_audit WHERE id='PCA-RECOVERY-ROLLBACK'").fetchone();checks+=1
                                    try:
                                        with audit_pool.transaction() as c:c.execute("UPDATE email_outbox SET status='sent'")
                                    except errors.InsufficientPrivilege:checks+=1
                                    else:raise AssertionError("Provider audit login wrote mail")
                                try:AIP._finish_provider_audit({},meta)
                                except RuntimeError:checks+=1
                                else:raise AssertionError("Audit scope leaked")

                            for pool,sql in ((swap_pool,"UPDATE display_id_counters SET n=0"),(draft_pool,"SELECT allocate_display_id('email_outbox')"),(swap_pool,"SELECT allocate_display_id('contacts')")):
                                try:
                                    with pool.transaction() as c:c.execute(sql)
                                except errors.InsufficientPrivilege:checks+=1
                                else:raise AssertionError("Counter privilege escaped")

                            failed_id=ids["failed-fixture"]
                            failed_permit=claim_isolated(draft_pool,claim_pool,failed_id,transport=transport,key=key)
                            def fail(reason="recovery_ai_copy_invalid",token=failed_permit["claim_token"]):
                                return record_fixture_generation_failure(swap_pool,failed_id,token=token,reason=reason)
                            try:fail("provider_timeout")
                            except PermissionError:checks+=1
                            else:raise AssertionError("Unknown outcome released")
                            try:fail(token="wrong")
                            except RuntimeError as exc:assert str(exc)=="recovery_generation_claim_mismatch";checks+=1
                            else:raise AssertionError("Wrong token released")
                            with patch.object(R,"_transition",side_effect=RuntimeError("fixture failure audit unavailable")):
                                try:fail()
                                except RuntimeError as exc:assert str(exc)=="fixture failure audit unavailable";checks+=1
                                else:raise AssertionError("Partial failure release")
                            with admin.transaction():
                                assert admin.execute("SELECT count(*) FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(failed_id,)).fetchone()[0]==1;checks+=1
                                assert admin.execute("SELECT state,draft_attempts FROM p3_prospect.crm_contact_recovery_jobs WHERE id=%s",(failed_id,)).fetchone()[:]==("ready_for_draft",0);checks+=1
                            assert fail()["claim_released"];checks+=1
                            with admin.transaction():
                                assert admin.execute("SELECT state,draft_attempts,last_draft_date FROM p3_prospect.crm_contact_recovery_jobs WHERE id=%s",(failed_id,)).fetchone()[:]==("retry_wait",1,R.nowstr()[:10]);checks+=1
                                assert not admin.execute("SELECT 1 FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(failed_id,)).fetchone();checks+=1
                                assert admin.execute("SELECT count(*) FROM p3_prospect.email_outbox WHERE customer_id='failed-fixture'").fetchone()[0]==0;checks+=1
                                admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET state='ready_for_draft' WHERE id=%s",(failed_id,))
                            try:claim_isolated(draft_pool,claim_pool,failed_id,transport=transport,key=key)
                            except RuntimeError as exc:assert str(exc)=="one_generation_attempt_per_day";checks+=1
                            else:raise AssertionError("Same-day generation retry")
                            from postgres_recovery_provider import Fixture
                            import provider_profiles as PROFILES
                            import provider_efficiency_guard as EFF
                            from contextlib import ExitStack
                            settings=root/"fixture_provider_settings.json"
                            external=PROFILES.save(settings,{"name":"Fixture external","model":"fixture-model","base_url":"https://example.invalid/v1","api_key":"synthetic-key"})
                            PROFILES.configure_task_routes(settings,{"simple":[external],"reasoning":["codex",external]},True)
                            mock_calls=[]
                            response_mode=["ok"]
                            def model_response(request):
                                mock_calls.append(request.url.path)
                                with publication_lock(root,exclusive=True):
                                    pass
                                with closing(PG.connect(root)) as observer:
                                    with observer.transaction():
                                        observer.execute("LOCK TABLE p3_prospect.contacts IN EXCLUSIVE MODE NOWAIT")
                                if response_mode[0]=="unknown":return httpx.Response(503)
                                if response_mode[0]=="quota" and request.url.path=="/codex":return httpx.Response(429)
                                result={"summary":"Synthetic","draft_strategy":"direct","personalization_basis":[],"focus_products":[],
                                    "suggested_subject":"Additive supply","suggested_body":"Hello Fixture Buyer, we supply polymer additives.",
                                    "suggested_message":"","confidence":0.9,"risk_flags":[]}
                                if response_mode[0]=="layer_reject":
                                    result["suggested_body"]="We supply AO-999999."
                                    result["focus_products"]=["AO-999999"]
                                if AIP.RESEARCH_POLICY.enabled("generate_initial_outreach_v1"):
                                    result["research"]={"status":"not_needed","strategy":"fixture","sources":[],"conflicts":[],"limitations":[],
                                        "writing_decision":{"objective":"introduction","selected_products":[],"evidence_basis":[],"actual_risks":[]}}
                                return httpx.Response(200,json=result)
                            @contextmanager
                            def model_fixture():
                                with open_runtime(postgres_root=root,postgres_role=AUDIT_ROLE,postgres_password=audit_password,postgres_schema_contract=contract,max_size=1) as ap,ExitStack() as stack:
                                    for k,v in (("RUNTIME_SETTINGS_PATH",settings),("MODE","codex"),("MODEL","fixture-model"),("CODEX_CWD",str(root))):
                                        stack.enter_context(patch.object(AIP,k,v))
                                    stack.enter_context(patch.object(AIP,"resolve_codex_bin",return_value="/nonexistent/fixture-codex"))
                                    stack.enter_context(patch.object(db,"get_conn",side_effect=AssertionError("SQLite Provider fallback")))
                                    stack.enter_context(patch.object(PRODUCT_ID,"PATH",identity_fixture))
                                    stack.enter_context(patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"))
                                    yield Fixture(root,ap,httpx.MockTransport(model_response))
                            def check_trial_provider():
                                nonlocal checks
                                import lanjing_intake_trial_service as TRIAL
                                from postgres_recovery_provider import exercise_trial_provider, YIELD_TASK
                                from provider_audit_repository import ProviderAuditRepository
                                cid="trial-draft-fixture-provider";ct=cid+"-contact";email="buyer@trial-provider.com"
                                both("INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,'Fixture Pipe Manufacturer','trial-provider.com','Turkey','Europe/Istanbul','usr_recovery_fixture','Customer Intake','待背调',1,?)",(cid,INTAKE.HOLD))
                                both("INSERT INTO contacts(id,customer_id,name,role,role_class,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,'Fixture Buyer','Purchasing Manager','采购',?,'Agent官网研究:https://trial-provider.com/contact','通过',1,?,0)",(ct,cid,email,STAMP))
                                both("INSERT INTO crm_customer_intake(id,customer_id,owner_user_id,source,request_key,status,created_at,updated_at) VALUES('trial-provider-source',?,'usr_recovery_fixture','manual_quick','trial-provider-source','created_hold',?,?)",(cid,STAMP,STAMP))
                                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,updated_at) VALUES(?,'pending',0,?,?)",(cid,STAMP,STAMP))
                                both("INSERT INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES(?,'passed','valid',1,0,0,?,?,'2026-12-14 00:00:00')",(email,STAMP,STAMP))
                                with model_fixture() as fixture:
                                    start=len(mock_calls)
                                    result,trace=exercise_trial_provider(fixture,swap_pool,cid,ct,knowledge=knowledge)
                                    assert result[2]=="ai_provider",(result,trace);checks+=1
                                    assert mock_calls[start:]==["/codex"];checks+=1
                                    with admin.transaction():
                                        audit=admin.execute("SELECT id,status,receipt_source,receipt_id FROM p3_prospect.provider_call_audit WHERE customer_id=%s AND task_name=%s",(cid,"generate_initial_outreach_v1")).fetchall()
                                        assert len(audit)==1 and tuple(audit[0][1:3])==("completed","synthetic_fixture") and audit[0][3];checks+=1
                                        assert admin.execute("SELECT 1 FROM p3_prospect.provider_prompt_context_audit WHERE audit_id=%s",(audit[0][0],)).fetchone();checks+=1
                                        row=admin.execute("SELECT evidence_hash,last_outcome,attempt_count,accepted_count FROM p3_prospect.provider_copy_yield WHERE customer_id=%s AND task_name=%s",(cid,YIELD_TASK)).fetchone()
                                        assert row and tuple(row[1:])==("accepted",1,1),row;checks+=1
                                        digest=row[0]
                                    replayed,trace=exercise_trial_provider(fixture,swap_pool,cid,ct,knowledge=knowledge)
                                    assert replayed[2]=="ai_provider" and len(mock_calls)==start+1,(replayed,trace);checks+=1
                                    with admin.transaction():
                                        row2=admin.execute("SELECT evidence_hash,last_outcome,attempt_count,accepted_count FROM p3_prospect.provider_copy_yield WHERE customer_id=%s AND task_name=%s",(cid,YIELD_TASK)).fetchone()
                                        assert row2 and tuple(row2)==(digest,"accepted",1,1),row2;checks+=1
                                    with swap_pool.transaction() as c:
                                        EFF.mark(c,cid,digest,"provider_copy_rejected",reason="fixture central reject",task_name=YIELD_TASK,repository=ProviderAuditRepository(c,dialect="postgresql"))
                                    result,trace=exercise_trial_provider(fixture,swap_pool,cid,ct,knowledge=knowledge)
                                    assert result[2]=="provider_copy_rejected_cached" and len(mock_calls)==start+1;checks+=1
                                    # New isolated attempt tests the original receipt uncertainty path.
                                    both("UPDATE crm_intake_trial_jobs SET attempts=1 WHERE customer_id=?",(cid,))
                                    both("UPDATE customers SET profile_md=? WHERE id=?",("New synthetic independent source",cid))
                                    with admin.transaction():
                                        admin.execute("DELETE FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid,))
                                    response_mode[0]="unknown"
                                    first,trace=exercise_trial_provider(fixture,swap_pool,cid,ct,knowledge=knowledge)
                                    assert first[2] in ("provider_error","provider_receipt_unsettled"),(first,trace);checks+=1
                                    assert len(mock_calls)==start+2;checks+=1
                                    with admin.transaction():
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone();checks+=1
                                        admin.execute("DELETE FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid,))
                                    second,trace=exercise_trial_provider(fixture,swap_pool,cid,ct,knowledge=knowledge)
                                    assert second[2]=="provider_receipt_unsettled" and len(mock_calls)==start+2,(second,trace);checks+=1
                                    # Increment attempts across retry; prior uncertain receipt must still block a new call.
                                    both("UPDATE crm_intake_trial_jobs SET attempts=2 WHERE customer_id=?",(cid,))
                                    third,trace=exercise_trial_provider(fixture,swap_pool,cid,ct,knowledge=knowledge)
                                    assert third[2]=="provider_receipt_unsettled" and len(mock_calls)==start+2,(third,trace);checks+=1
                                    response_mode[0]="ok"
                                    # Three-layer shadow and v3 active modes on a clean synthetic trial customer.
                                    cid2="trial-draft-fixture-provider-3layer";ct2=cid2+"-contact";email2="buyer@trial-3layer.com"
                                    both("INSERT INTO customers(id,name,domain,country,tz,owner_user_id,source_primary,status,excluded,exclude_reason) VALUES(?,'Fixture 3Layer Manufacturer','trial-3layer.com','Turkey','Europe/Istanbul','usr_recovery_fixture','Customer Intake','待背调',1,?)",(cid2,INTAKE.HOLD))
                                    both("INSERT INTO contacts(id,customer_id,name,role,role_class,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,'Fixture Buyer 2','Purchasing Manager','采购',?,'Agent官网研究:https://trial-3layer.com/contact','通过',1,?,0)",(ct2,cid2,email2,STAMP))
                                    both("INSERT INTO crm_customer_intake(id,customer_id,owner_user_id,source,request_key,status,created_at,updated_at) VALUES('trial-3layer-source',?,'usr_recovery_fixture','manual_quick','trial-3layer-source','created_hold',?,?)",(cid2,STAMP,STAMP))
                                    both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,attempts,next_attempt_at,updated_at) VALUES(?,'pending',0,?,?)",(cid2,STAMP,STAMP))
                                    both("INSERT INTO crm_qev_verifications(email,status,verdict,safe_to_send,accept_all,disposable,checked_at,updated_at,valid_until) VALUES(?,'passed','valid',1,0,0,?,?,'2026-12-14 00:00:00')",(email2,STAMP,STAMP))
                                    prev_modes=os.environ.get("AI_WRITING_PIPELINE_MODES")
                                    try:
                                        os.environ["AI_WRITING_PIPELINE_MODES"]=json.dumps({"first_touch":"shadow"})
                                        sh_res,sh_trace=exercise_trial_provider(fixture,swap_pool,cid2,ct2,knowledge=knowledge)
                                        assert sh_res[2]=="ai_provider" and sh_trace.get("three_layer_mode")=="shadow" and sh_trace.get("three_layer_context_hash") and len(mock_calls)==start+3,(sh_res,sh_trace);checks+=1
                                        both("UPDATE crm_intake_trial_jobs SET attempts=1 WHERE customer_id=?",(cid2,))
                                        with admin.transaction():
                                            admin.execute("DELETE FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid2,))
                                        os.environ["AI_WRITING_PIPELINE_MODES"]=json.dumps({"first_touch":"v3"})
                                        v3_res,v3_trace=exercise_trial_provider(fixture,swap_pool,cid2,ct2,knowledge=knowledge)
                                        assert v3_res[2]=="ai_provider" and v3_trace.get("three_layer_mode")=="v3" and v3_trace.get("three_layer_context_hash") and len(mock_calls)==start+4,(v3_res,v3_trace);checks+=1
                                        both("UPDATE crm_intake_trial_jobs SET attempts=2 WHERE customer_id=?",(cid2,))
                                        both("UPDATE customers SET profile_md=? WHERE id=?",("Layer 3 rejection fixture source",cid2))
                                        with admin.transaction():
                                            admin.execute("DELETE FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(cid2,))
                                        response_mode[0]="layer_reject"
                                        lr_res,lr_trace=exercise_trial_provider(fixture,swap_pool,cid2,ct2,knowledge=knowledge)
                                        assert lr_res[2]=="provider_result_evidence_review" and len(mock_calls)==start+5,(lr_res,lr_trace);checks+=1
                                        with admin.transaction():
                                            lr_row=admin.execute("SELECT last_outcome,attempt_count FROM p3_prospect.provider_copy_yield WHERE customer_id=%s AND task_name=%s",(cid2,YIELD_TASK)).fetchone()
                                            assert lr_row,(cid2,lr_row)
                                        lr_rep,lr_rep_trace=exercise_trial_provider(fixture,swap_pool,cid2,ct2,knowledge=knowledge)
                                        assert lr_rep[2]=="provider_copy_rejected_cached" and len(mock_calls)==start+5,(lr_rep,lr_rep_trace);checks+=1
                                        with admin.transaction():
                                            lr_row2=admin.execute("SELECT last_outcome,attempt_count FROM p3_prospect.provider_copy_yield WHERE customer_id=%s AND task_name=%s",(cid2,YIELD_TASK)).fetchone()
                                            assert tuple(lr_row2)==tuple(lr_row) and lr_row2[0]=="provider_copy_rejected",(tuple(lr_row),tuple(lr_row2));checks+=1
                                    finally:
                                        response_mode[0]="ok"
                                        if prev_modes is None:os.environ.pop("AI_WRITING_PIPELINE_MODES",None)
                                        else:os.environ["AI_WRITING_PIPELINE_MODES"]=prev_modes
                                    for table in ("crm_intake_trial_jobs","crm_customer_intake","contacts"):
                                        both(f"DELETE FROM {table} WHERE customer_id=?",(cid2,))
                                    both("DELETE FROM crm_qev_verifications WHERE email=?",(email2,))
                                    both("DELETE FROM customers WHERE id=?",(cid2,))
                                both("DELETE FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,))
                                both("DELETE FROM crm_customer_intake WHERE customer_id=?",(cid,))
                                both("DELETE FROM crm_qev_verifications WHERE email=?",(email,))
                                both("DELETE FROM contacts WHERE customer_id=?",(cid,))
                            check_trial_provider()
                            for label in ("provider-unknown","provider-quota","provider-paused","provider-audit-failure","provider-final-reject","provider-layer-reject","provider-fence-busy","provider-source-change"):
                                permit=claim_isolated(draft_pool,claim_pool,ids[label],transport=transport,key=key)
                                response_mode[0]="unknown" if label=="provider-unknown" else "quota" if label=="provider-quota" else "layer_reject" if label=="provider-layer-reject" else "ok"
                                def invoke(fixture):
                                    return swap_fixture(draft_pool,swap_pool,ids[label],token=permit["claim_token"],new_id="EML-fixture-swap-"+label,new_task_id="TSK-fixture-recovery-"+label,transport=transport,key=key,knowledge=knowledge,provider_fixture=fixture)
                                start=len(mock_calls)
                                with model_fixture() as fixture:
                                    if label=="provider-unknown":
                                        for attempt in range(2):
                                            try:invoke(fixture)
                                            except (AIP.EmailAIError,AIP.RECEIPTS.OutcomeUncertain,AIP.RECEIPTS.DuplicatePending):checks+=1
                                            else:raise AssertionError("Unknown Provider output persisted")
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        assert inspect_fixture_outcome(swap_pool,ids[label])["outcome"]=="claim_present_requires_reconciliation";checks+=1
                                        with patch.object(EFF,"can_attempt",return_value=False):
                                            try:invoke(fixture)
                                            except (AIP.RECEIPTS.OutcomeUncertain,AIP.RECEIPTS.DuplicatePending):checks+=1
                                            else:raise AssertionError("Rejection cache released uncertain call")
                                        assert inspect_fixture_outcome(swap_pool,ids[label])["outcome"]=="claim_present_requires_reconciliation";checks+=1
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                    elif label in ("provider-final-reject","provider-layer-reject"):
                                        import postgres_recovery_draft_swap as SWAP
                                        from contextlib import nullcontext
                                        original=COPY.review_copy_proposal
                                        def forbidden_copy(*args,**kwargs):
                                            result=original(*args,**kwargs)
                                            # Simulate a defect in the upstream semantic reviewer;
                                            # the independent original final gate must still reject.
                                            return result[0],"We previously supplied your company as Luoke.",result[2]
                                        override=patch.object(COPY,"review_copy_proposal",side_effect=forbidden_copy) if label=="provider-final-reject" else nullcontext()
                                        with override:
                                            with patch.object(R,"_transition",side_effect=RuntimeError("fixture rejection state write failed")):
                                                try:invoke(fixture)
                                                except RuntimeError as exc:assert str(exc)=="fixture rejection state write failed";checks+=1
                                                else:raise AssertionError("Partial rejection committed")
                                            with admin.transaction():
                                                assert not admin.execute("SELECT 1 FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(label,)).fetchone();checks+=1
                                                assert admin.execute("SELECT 1 FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(ids[label],)).fetchone();checks+=1
                                            result=invoke(fixture)
                                        assert not result["created"] and result["claim_released"] and result["state"]=="retry_wait";checks+=1
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        with admin.transaction():
                                            row=admin.execute("SELECT last_outcome,rejected_count,attempt_count,reason FROM p3_prospect.provider_copy_yield WHERE customer_id=%s AND task_name='generate_initial_outreach_v1:central_copy_gate'",(label,)).fetchone()
                                            assert row[0]==("approval_policy" if label=="provider-final-reject" else "provider_copy_rejected") and row[1:3]==(1,1);checks+=1
                                            if label=="provider-final-reject":
                                                assert "legacy_luoke_brand_in_lanjing_copy" in row[3];checks+=1
                                            assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(label,)).fetchone();checks+=1
                                            assert not admin.execute("SELECT 1 FROM p3_prospect.tasks WHERE customer_id=%s",(label,)).fetchone();checks+=1
                                            assert not admin.execute("SELECT 1 FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(ids[label],)).fetchone();checks+=1
                                            # Emulate the next eligible day, not a same-day retry.
                                            admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET state='ready_for_draft',last_draft_date='2020-01-01',updated_at='2026-11-30 10:22:00' WHERE id=%s",(ids[label],))
                                        permit=claim_isolated(draft_pool,claim_pool,ids[label],transport=transport,key=key)
                                        assert not invoke(fixture)["created"];checks+=1
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        with admin.transaction():
                                            assert admin.execute("SELECT rejected_count,attempt_count FROM p3_prospect.provider_copy_yield WHERE customer_id=%s",(label,)).fetchone()[:]==(1,1);checks+=1
                                            # New real customer evidence invalidates the old rejection.
                                            admin.execute("UPDATE p3_prospect.customers SET customer_type='Polymer compound manufacturer' WHERE id=%s",(label,))
                                            admin.execute("UPDATE p3_prospect.crm_contact_recovery_jobs SET state='ready_for_draft',last_draft_date='2020-01-01' WHERE id=%s",(ids[label],))
                                        response_mode[0]="ok"
                                        permit=claim_isolated(draft_pool,claim_pool,ids[label],transport=transport,key=key)
                                        assert invoke(fixture)["created"];checks+=1
                                        assert mock_calls[start:]==["/codex","/codex"];checks+=1
                                    elif label=="provider-source-change":
                                        import postgres_recovery_draft_swap as SWAP
                                        original_generate=SWAP.ADAPTER.generate_prepared
                                        original_bytes=identity_fixture.read_bytes()
                                        candidate=root/"fixture_identity_next.json"
                                        def changed_sources(*args,**kwargs):
                                            result=original_generate(*args,**kwargs)
                                            candidate.write_bytes(original_bytes+b" ")
                                            publish_private(root,candidate,identity_fixture)
                                            return result
                                        with patch.object(SWAP.ADAPTER,"generate_prepared",side_effect=changed_sources):
                                            try:invoke(fixture)
                                            except RuntimeError as exc:assert str(exc)=="recovery_writer_context_changed";checks+=1
                                            else:raise AssertionError("Stale source result persisted")
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        assert inspect_fixture_outcome(swap_pool,ids[label])["outcome"]=="claim_present_requires_reconciliation";checks+=1
                                        try:invoke(fixture)
                                        except RuntimeError as exc:assert str(exc)=="recovery_provider_input_changed";checks+=1
                                        else:raise AssertionError("Changed source reused old receipt")
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        candidate.write_bytes(original_bytes)
                                        publish_private(root,candidate,identity_fixture)
                                        original_transition=R._transition
                                        def blocked_publication(*args,**kwargs):
                                            nonlocal checks
                                            candidate.write_bytes(original_bytes+b" ")
                                            try:publish_private(root,candidate,identity_fixture)
                                            except BlockingIOError:checks+=1
                                            else:raise AssertionError("Final transaction allowed source publication")
                                            return original_transition(*args,**kwargs)
                                        with patch.object(R,"_transition",side_effect=blocked_publication):
                                            assert invoke(fixture)["created"];checks+=1
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        with admin.transaction():
                                            row=admin.execute("SELECT ai_metadata_json FROM p3_prospect.email_outbox WHERE id=%s",("EML-fixture-swap-"+label,)).fetchone()
                                            assert json.loads(row[0])["writer_source_revision"]==SourceBundle(knowledge).revision;checks+=1
                                    elif label=="provider-fence-busy":
                                        import postgres_writer_consistency as FENCE
                                        original_acquire=FENCE.acquire
                                        def competing_writer(conn):
                                            with closing(PG.connect(root)) as other,other.transaction():
                                                other.execute("UPDATE p3_prospect.contacts SET name=name WHERE id=%s",(label+"-alt",))
                                                return original_acquire(conn)
                                        with patch.object(FENCE,"acquire",side_effect=competing_writer):
                                            try:invoke(fixture)
                                            except errors.LockNotAvailable:checks+=1
                                            else:raise AssertionError("Paid result bypassed concurrent writer")
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        assert inspect_fixture_outcome(swap_pool,ids[label])["outcome"]=="claim_present_requires_reconciliation";checks+=1
                                        with admin.transaction():
                                            assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE customer_id=%s",(label,)).fetchone();checks+=1
                                        # Replay the completed receipt, not the paid call.
                                        assert invoke(fixture)["created"];checks+=1
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                    elif label=="provider-audit-failure":
                                        from provider_audit_repository import ProviderAuditRepository
                                        with patch.object(ProviderAuditRepository,"save_audit",side_effect=RuntimeError("fixture audit commit unavailable")):
                                            try:invoke(fixture)
                                            except RuntimeError as exc:assert str(exc)=="fixture audit commit unavailable";checks+=1
                                            else:raise AssertionError("Missing audit accepted")
                                        try:invoke(fixture)
                                        except (AIP.RECEIPTS.OutcomeUncertain,AIP.RECEIPTS.DuplicatePending):checks+=1
                                        else:raise AssertionError("Unsettled audit replayed")
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                        assert inspect_fixture_outcome(swap_pool,ids[label])["outcome"]=="claim_present_requires_reconciliation";checks+=1
                                    elif label=="provider-paused":
                                        EFF.trip(settings,"quota exhausted")
                                        external_settings=PROFILES.quota_settings(settings,PROFILES.find(PROFILES.read(settings),external))
                                        EFF.trip(external_settings,"quota exhausted")
                                        try:invoke(fixture)
                                        except AIP.ProviderQuotaError:checks+=1
                                        else:raise AssertionError("Paused Provider invoked")
                                        assert mock_calls[start:]==[];checks+=1
                                        assert inspect_fixture_outcome(swap_pool,ids[label])["outcome"]=="claim_present_requires_reconciliation";checks+=1
                                        EFF.state_path(settings).unlink(missing_ok=True)
                                        EFF.state_path(external_settings).unlink(missing_ok=True)
                                        assert invoke(fixture)["created"];checks+=1
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                    else:
                                        assert invoke(fixture)["created"];checks+=1
                                        assert mock_calls[start:]==["/codex","/"+external];checks+=1
                                        with admin.transaction():
                                            row=admin.execute("SELECT ai_metadata_json FROM p3_prospect.email_outbox WHERE id=%s",("EML-fixture-swap-"+label,)).fetchone()
                                            proof=json.loads(row[0])["synthetic_provider_receipt"]
                                            assert proof["synthetic_fixture"] and proof["provider_profile_id"]==external;checks+=1
                                            assert admin.execute("SELECT receipt_source FROM p3_prospect.provider_call_audit WHERE id=%s",(proof["audit_id"],)).fetchone()[0]=="synthetic_fixture";checks+=1
                                EFF.state_path(settings).unlink(missing_ok=True)
                            response_mode[0]="ok"
                            for label in ("reuse-fixture","new-fixture"):
                                n=len(calls)
                                permit=claim_isolated(draft_pool,claim_pool,ids[label],transport=transport,key=key)
                                assert permit["original_task_id"]==("reuse-original" if label=="reuse-fixture" else None);checks+=1
                                eid="EML-10013" if label=="new-fixture" else "EML-fixture-swap-"+label
                                tid="TSK-10021" if label=="new-fixture" else None
                                def finish(writer_result=None):
                                    with patch.object(PRODUCT_ID,"PATH",identity_fixture),patch.object(FIRST.LBC,"PUBLIC_BRAND","lanjing"):
                                        return swap_fixture(draft_pool,swap_pool,ids[label],token=permit["claim_token"],new_id=None if tid else eid,transport=transport,key=key,new_task_id=None,writer_result=writer_result,knowledge=knowledge)
                                if label=="reuse-fixture":
                                    try:finish({"suggested_subject":"Unknown grade","suggested_body":"We supply AO-999999.","focus_products":["AO-999999"]})
                                    except RuntimeError as exc:assert str(exc)=="recovery_three_layer_fact_review_rejected";checks+=1
                                    else:raise AssertionError("Unknown grade persisted")
                                    # Mutate a fact after the model returns, before final transaction.
                                    import postgres_recovery_draft_swap as SWAP
                                    original_exercise=SWAP.ADAPTER.generate_prepared
                                    def changed_context(*args,**kwargs):
                                        result=original_exercise(*args,**kwargs)
                                        with admin.transaction():admin.execute("UPDATE p3_prospect.customers SET notes='Changed evidence' WHERE id='reuse-fixture'")
                                        return result
                                    with patch.object(SWAP.ADAPTER,"generate_prepared",side_effect=changed_context):
                                        try:finish({"suggested_subject":"Additive supply","suggested_body":"Hello Fixture Buyer, we supply polymer additives."})
                                        except RuntimeError as exc:assert str(exc)=="recovery_writer_context_changed";checks+=1
                                        else:raise AssertionError("Stale model context persisted")
                                    with admin.transaction():admin.execute("UPDATE p3_prospect.customers SET notes=NULL WHERE id='reuse-fixture'")
                                    def changed_archive(*args,**kwargs):
                                        result=original_exercise(*args,**kwargs)
                                        with closing(sqlite3.connect(archive_path)) as archive:
                                            archive.execute("INSERT INTO customer_identity(identity_id,legacy_customer_id,name,normalized_name,domain) VALUES('KID:CUS-99997','CUS-99997','Fixture reuse','fixturereuse','reuse-fixture.example.invalid')");archive.commit()
                                        return result
                                    with patch.object(SWAP.ADAPTER,"generate_prepared",side_effect=changed_archive):
                                        try:finish({"suggested_subject":"Additive supply","suggested_body":"Hello Fixture Buyer, we supply polymer additives."})
                                        except RuntimeError as exc:assert str(exc)=="recovery_writer_context_changed";checks+=1
                                        else:raise AssertionError("Changed archive persisted")
                                    with closing(sqlite3.connect(archive_path)) as archive:
                                        archive.execute("DELETE FROM customer_identity WHERE legacy_customer_id='CUS-99997'");archive.commit()
                                with patch.object(R,"_transition",side_effect=RuntimeError("fixture late write failure")):
                                    try:finish()
                                    except RuntimeError as exc:assert str(exc)=="fixture late write failure";checks+=1
                                    else:raise AssertionError("Partial no-old transaction accepted")
                                with admin.transaction():
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.email_outbox WHERE id=%s",(eid,)).fetchone();checks+=1
                                    if tid:
                                        assert not admin.execute("SELECT 1 FROM p3_prospect.tasks WHERE id=%s",(tid,)).fetchone();checks+=1
                                        assert dict(admin.execute("SELECT entity,n FROM p3_prospect.display_id_counters").fetchall())["email_outbox"]==10012;checks+=1
                                        assert dict(admin.execute("SELECT entity,n FROM p3_prospect.display_id_counters").fetchall())["tasks"]==10020;checks+=1
                                    else:assert admin.execute("SELECT note FROM p3_prospect.tasks WHERE id='reuse-original'").fetchone()[0]==reuse_note;checks+=1
                                if label=="new-fixture":
                                    class LostSwapAck:
                                        @contextmanager
                                        def transaction(self,*,read_only=False):
                                            with swap_pool.transaction(read_only=read_only) as c:yield c
                                            if not read_only:raise OutcomeUnknown("fixture swap acknowledgement lost")
                                    try:swap_fixture(draft_pool,LostSwapAck(),ids[label],token=permit["claim_token"],new_id=None,transport=transport,key=key,new_task_id=None)
                                    except OutcomeUnknown:checks+=1
                                    else:raise AssertionError("Unknown swap returned success")
                                    outcome=inspect_fixture_outcome(swap_pool,ids[label])
                                    assert outcome=={"outcome":"draft_committed","new_email_id":eid,"retry_allowed":False};checks+=1
                                else:
                                    with model_fixture() as fixture:
                                        def routed_finish():
                                            return swap_fixture(draft_pool,swap_pool,ids[label],token=permit["claim_token"],new_id=eid,transport=transport,key=key,knowledge=knowledge,provider_fixture=fixture)
                                        start=len(mock_calls)
                                        with patch.object(R,"_transition",side_effect=RuntimeError("fixture routed write failure")):
                                            try:routed_finish()
                                            except RuntimeError as exc:assert str(exc)=="fixture routed write failure";checks+=1
                                            else:raise AssertionError("Partial routed write")
                                        # A route change or missing audit must not silently reuse
                                        # a completed result, and must never buy another result.
                                        PROFILES.configure_task_routes(settings,{"simple":[external],"reasoning":[external]},True)
                                        try:routed_finish()
                                        except RuntimeError as exc:assert str(exc)=="recovery_provider_cached_route_changed";checks+=1
                                        else:raise AssertionError("Disallowed cached route reused")
                                        PROFILES.configure_task_routes(settings,{"simple":[external],"reasoning":["codex",external]},True)
                                        with admin.transaction():
                                            audit_id=admin.execute("SELECT id FROM p3_prospect.provider_call_audit WHERE customer_id='reuse-fixture' AND receipt_source='synthetic_fixture' AND status='completed' AND receipt_id IS NOT NULL").fetchone()[0]
                                            admin.execute("UPDATE p3_prospect.provider_call_audit SET receipt_source='fixture_unverified' WHERE id=%s",(audit_id,))
                                        try:routed_finish()
                                        except RuntimeError as exc:assert str(exc)=="recovery_provider_cached_audit_unverified";checks+=1
                                        else:raise AssertionError("Missing cached audit accepted")
                                        with admin.transaction():admin.execute("UPDATE p3_prospect.provider_call_audit SET receipt_source='synthetic_fixture' WHERE id=%s",(audit_id,))
                                        result=routed_finish()
                                        assert mock_calls[start:]==["/codex"];checks+=1
                                    assert result["created"] and not result["sent"] and result["old_email_id"] is None and len(calls)==n;checks+=1
                                with admin.transaction():
                                    row=dict(admin.execute("SELECT * FROM p3_prospect.email_outbox WHERE id=%s",(eid,)).fetchone())
                                    assert row["task_id"]==(tid or "reuse-original") and row["ai_provider"]=="fixture" and row["send_at_beijing"] and compute_content_hash(row)==row["content_hash"];checks+=1
                                    assert "Fixture signature" in row["body_text"] and "<p>Fixture signature</p>" in row["body_html"];checks+=1
                                    metadata=json.loads(row["ai_metadata_json"])
                                    assert metadata["copy_origin"]=="synthetic_fixture" and metadata["qev_contact_recovery"]["job_id"]==ids[label] and metadata["human_approval_required"];checks+=1
                                    task=dict(admin.execute("SELECT * FROM p3_prospect.tasks WHERE id=%s",(row["task_id"],)).fetchone())
                                    assert task["processing_state"]=="awaiting_email_approval" and not task["is_send"] and task["requires_approval"];checks+=1
                                    if not tid:
                                        assert QDEP.dependency(task)["state"]=="draft_created" and QDEP.dependency(task)["contact_id"]==label+"-alt";checks+=1
                                        assert row["subject"]=="Additive supply" and "we supply polymer additives" in row["body_text"] and row["ai_context_hash"]==metadata["three_layer_context_hash"];checks+=1
                                    else:assert task["task_type"]=="first_touch";checks+=1
                                    assert admin.execute("SELECT outbox_id FROM p3_prospect.active_task_reservations WHERE task_id=%s",(row["task_id"],)).fetchone()[0]==eid;checks+=1
                                    assert not admin.execute("SELECT 1 FROM p3_prospect.recovery_draft_claims WHERE job_id=%s",(ids[label],)).fetchone();checks+=1
                    for sql in ("UPDATE email_outbox SET status='cancelled'","UPDATE contacts SET email='other@example.invalid'","UPDATE crm_contact_recovery_jobs SET state='completed'","SELECT credential_ref FROM mailbox_transport_profiles","SELECT credential_ref FROM crm_users","SELECT email FROM crm_qev_api_audit","UPDATE approval_runtime_config SET configured=false","UPDATE email_account_signatures SET signature_text='changed'","SELECT phone FROM prospect_contacts"):
                        try:
                            with draft_pool.transaction() as c:c.execute(sql)
                        except errors.InsufficientPrivilege:checks+=1
                        else:raise AssertionError("Unexpected prewrite privilege "+sql)
                # A later human restriction must not be overwritten by a
                # cached technical result, even with valid address MX proof.
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    admin.execute("UPDATE contacts SET verify_result='待核验',verify_note=%s,email_mx=0,verified_at=NULL WHERE id='purpose-buyer'",(C.PENDING_VERIFY_NOTE,))
                    admin.execute("INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) VALUES('contacts','purpose-buyer','verify_result','通过','待核验','web','fixture operator restriction',%s)",(STAMP,))
                local.execute("UPDATE contacts SET verify_result='待核验',verify_note=?,email_mx=0,verified_at=NULL WHERE id='purpose-buyer'",(C.PENDING_VERIFY_NOTE,))
                local.execute("INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) VALUES('contacts','purpose-buyer','verify_result','通过','待核验','web','fixture operator restriction',?)",(STAMP,));local.commit()
                with purpose_pool.transaction(read_only=True) as c:
                    port=PurposeWorkerPort(c)
                    candidate=dict(c.execute("SELECT id,customer_id,name,role,role_class,email,email_type,is_do_not_send,source,verified_at,email_mx,verify_result,verify_note,notes FROM contacts WHERE id='purpose-buyer'").fetchone())
                    assert P.apply_cached_mx(c,candidate,dict(port.customer("purpose")),repository=port)==candidate;checks+=1
                    sq=dict(local.execute("SELECT * FROM contacts WHERE id='purpose-buyer'").fetchone())
                    assert P.apply_cached_mx(local,sq,dict(local.execute("SELECT * FROM customers WHERE id='purpose'").fetchone()))==sq;checks+=1
                # Changed cancellation evidence after seed: no further
                # research or draft readiness, original needs-human decision.
                with admin.transaction():
                    admin.execute("UPDATE p3_prospect.personal_email_handoff_intents SET state='delivery_unknown' WHERE email_id='purpose-parent'")
                local.execute("UPDATE personal_email_handoff_intents SET state='delivery_unknown' WHERE email_id='purpose-parent'");local.commit()
                with patch.object(R,"nowstr",return_value="2026-11-30 10:21:00"):
                    reconcile_purpose(purpose_pool,configured_path=folder)
                    R.reconcile(local,seed=False,customer_ids=["purpose"]);local.commit()
                compare_state("needs_human");checks+=1
                for sql in ("UPDATE contacts SET email='other@example.invalid'","UPDATE contacts SET is_do_not_send=0","UPDATE email_outbox SET status='cancelled'","UPDATE tasks SET processing_state='idle'","UPDATE personal_email_handoff_intents SET state='cancelled'","UPDATE crm_qev_verifications SET verdict='valid'","DELETE FROM change_log"):
                    try:
                        with purpose_pool.transaction() as c:c.execute(sql)
                    except errors.InsufficientPrivilege:checks+=1
                    else:raise AssertionError("Unexpected purpose write "+sql)
    print(json.dumps({"qev_recovery_role_checks":checks,"ordinary_tables":report["ordinary_tables"],"production_rows_loaded":0,"real_external_calls":0,"full_recovery_ready":False}),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--bin",type=Path,required=True);p.add_argument("--schema-source",type=Path,required=True);a=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:run(admin,root,a.schema_source)
