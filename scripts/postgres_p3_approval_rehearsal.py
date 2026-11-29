#!/usr/bin/env python3
"""P3-3B real quota and draft SQL on isolated full-schema fixtures.
No network, signature freeze, approval dispatch, or production data.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from unittest.mock import patch
from postgres_isolated_rehearsal import cluster, PG, run_cmd
from postgres_catalog_shape import verify_shape
from postgres_p3_permissions import definer
from postgres_runtime_pool import RuntimePool
from approval_repository import PostgresApprovalRepository
import approval_budget_service as B
import account_limit_config as C
import approval_draft_persistence as D
import email_outbox_service as E
import whatsapp_outbox_service as W
import db

SCHEMA="p3_budget"
WORKER="p3_budget_worker"
ADMIN="p3_budget_config"
ROLES=(WORKER,ADMIN)
STAMP="2026-11-28 06:00:00"
CAPS={"email":4,"whatsapp":3,"procurement_daily":12,"prospect_daily":50}

def row_fields(statement,ident,cid):
    fields=dict.fromkeys(statement.parameters)
    fields.update(id=ident,customer_id=cid,created_at=STAMP,updated_at=STAMP,
                  status="awaiting_approval",approval_status="awaiting_approval",ai_metadata_json="{}")
    if statement is D.WHATSAPP:
        fields.update(recipient_name="Fixture",phone_e164="+12025550100",message="Synthetic draft",
                      mode="auto_send",send_at_beijing="2026-12-01 10:00:00")
        fields["content_hash"]=W.content_hash(fields)
    else:
        fields.update(to_addr="fixture@example.invalid",subject="Synthetic fixture",body_text="Fixture only",
                      attachments_json="[]",references_json="[]",send_at_beijing="2026-12-01 10:00:00")
        if statement is D.REPLY:
            fields.update(reply_to_inbound_id="IN-FIXTURE",in_reply_to="<fixture@example.invalid>",references_json='["<fixture@example.invalid>"]')
        fields["content_hash"]=E.compute_content_hash(fields)
    return fields

def persist(conn,statement,fields,pg=False):
    if pg:
        sql,args=statement.bind(fields,dialect="postgresql")
        conn.execute(sql,args)
    else:D.insert_sqlite(conn,statement,tuple(fields[k] for k in statement.parameters))

def fixtures(s):
    for uid,name,status in (("u1","Fixture A","active"),("u2","Fixture B","active"),("u3","Fixture C","suspended")):
        s.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES(?,?,?,?,?)",(uid,uid+"@example.invalid",name,"sales",status))
    for cid,owner in (("a","u1"),("b","u2"),("c",None),("d","u3")):
        s.execute("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(cid,"Fixture "+cid,owner))
    s.execute("INSERT INTO email_inbound(id,imap_folder,imap_uid,kind,match_status,customer_id) VALUES('IN-FIXTURE','INBOX','1','reply','matched','a')")
    for ident,cid,owner,status,approval,held in (
        ("e1","a",None,"draft","awaiting_approval",None),
        ("e2","b","u1","awaiting_approval","awaiting_approval",None),
        ("e3","b",None,"failed","awaiting_approval",None),
        ("e4","b","u2","awaiting_approval","awaiting_approval",STAMP),
        ("e5","b",None,"sent","awaiting_approval",None),
        ("e6","c",None,"draft","awaiting_approval",None),
        ("e7","d",None,"draft","awaiting_approval",None),
        ("e8","a","u1","approved","approved",None),
        ("e9","a",None,"cancelled","awaiting_approval",None)):
        s.execute("""INSERT INTO email_outbox(id,customer_id,sales_owner_user_id,status,approval_status,review_held_at)
          VALUES(?,?,?,?,?,?)""",(ident,cid,owner,status,approval,held))
    for ident,cid,status,owner in (("w1","a","draft","u2"),("w2","b","draft",None),("w3","c","draft",None),("w4","a","cancelled",None)):
        values=row_fields(D.WHATSAPP,ident,cid)
        values["status"]=status
        persist(s,D.WHATSAPP,values)
        s.execute("UPDATE whatsapp_outbox SET sales_owner_user_id=? WHERE id=?",(owner,ident))
    s.commit()

def setup(admin,s,*,source_path=None):
    from psycopg import sql
    from psycopg.types.json import Jsonb
    report=verify_shape(admin,extended=True,schema=SCHEMA,keep=True,source_path=source_path)
    passwords={r:secrets.token_urlsafe(32) for r in ROLES}
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_budget,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute("SET LOCAL password_encryption='scram-sha-256'")
        for role,pw in passwords.items():
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Identifier(role),sql.Literal(pw)))
        admin.execute("CREATE ROLE p3_budget_guard NOLOGIN NOSUPERUSER NOBYPASSRLS")
        for table,cols,clause in (
            ("crm_users","id,username,display_name,role,status",""),
            ("customers","id,name,owner_user_id"," WHERE id IN ('a','b','c','d')"),
            ("email_inbound","id,imap_folder,imap_uid,kind,match_status,customer_id"," WHERE id='IN-FIXTURE'"),
            ("email_outbox","id,customer_id,sales_owner_user_id,status,approval_status,review_held_at"," WHERE id LIKE 'e%'"),
            ("whatsapp_outbox",",".join((*D.WA_FIELDS,"sales_owner_user_id"))," WHERE id LIKE 'w%'")):
            rows=[tuple(r) for r in s.execute("SELECT "+cols+" FROM "+table+clause)]
            if rows:
                with closing(admin.cursor()) as cur:
                    cur.executemany("INSERT INTO "+table+"("+cols+") VALUES("+",".join(["%s"]*len(rows[0]))+")",rows)
        admin.execute("CREATE TABLE approval_runtime_config(id integer PRIMARY KEY CHECK(id=1),configured boolean NOT NULL,payload jsonb NOT NULL)")
        admin.execute("INSERT INTO approval_runtime_config VALUES(1,false,%s)",(Jsonb(C.read(s)),))
        roles=",".join(ROLES)
        admin.execute("GRANT USAGE ON SCHEMA p3_budget TO "+roles+",p3_budget_guard")
        admin.execute("GRANT SELECT ON approval_runtime_config TO "+roles+",p3_budget_guard")
        admin.execute("GRANT UPDATE(configured,payload) ON approval_runtime_config TO "+ADMIN)
        admin.execute("GRANT UPDATE(configured) ON approval_runtime_config TO p3_budget_guard")
        admin.execute("GRANT SELECT(id,owner_user_id) ON customers TO "+roles)
        admin.execute("GRANT SELECT(id,display_name,role,status) ON crm_users TO "+roles)
        admin.execute("GRANT SELECT(id,customer_id,sales_owner_user_id,status,approval_status,review_held_at) ON email_outbox TO "+roles)
        admin.execute("GRANT SELECT(id,customer_id,status,approval_status) ON whatsapp_outbox TO "+roles)
        admin.execute("GRANT INSERT("+",".join(sorted(set(D.FOLLOWUP_FIELDS)|set(D.REPLY_FIELDS)))+") ON email_outbox TO "+WORKER)
        admin.execute("GRANT INSERT("+",".join(D.WA_FIELDS)+") ON whatsapp_outbox TO "+WORKER)
        admin.execute("GRANT UPDATE(review_held_at,updated_at) ON email_outbox TO "+WORKER)
        for table in ("email_outbox","whatsapp_outbox"):
            admin.execute("ALTER TABLE "+table+" ENABLE ROW LEVEL SECURITY")
            admin.execute("CREATE POLICY budget_read ON "+table+" FOR SELECT TO "+roles+" USING(true)")
            admin.execute("CREATE POLICY pending_insert ON "+table+" FOR INSERT TO "+WORKER+
                " WITH CHECK(status IN ('draft','awaiting_approval') AND approval_status='awaiting_approval')")
        admin.execute("CREATE POLICY hold_only ON email_outbox FOR UPDATE TO "+WORKER+
            " USING(status IN ('draft','awaiting_approval') AND approval_status!='approved' AND review_held_at IS NULL)"+
            " WITH CHECK(status IN ('draft','awaiting_approval') AND approval_status!='approved' AND review_held_at IS NOT NULL)")
        definer(admin,SCHEMA,"lock_approval_runtime","","void","""BEGIN
          PERFORM 1 FROM approval_runtime_config WHERE id=1 FOR UPDATE;
          IF NOT FOUND THEN RAISE EXCEPTION 'missing config'; END IF;
        END""","p3_budget_guard",ROLES)
        definer(admin,SCHEMA,"serialize_occupancy","","trigger","""BEGIN
          PERFORM lock_approval_runtime(); RETURN NULL;
        END""","p3_budget_guard",())
        for table in ("email_outbox","whatsapp_outbox","customers","crm_users"):
            admin.execute("CREATE TRIGGER budget_lock BEFORE INSERT OR UPDATE OR DELETE ON "+table+" FOR EACH STATEMENT EXECUTE FUNCTION serialize_occupancy()")
        admin.execute("GRANT SELECT,INSERT,DELETE ON active_task_reservations TO p3_budget_guard")
        admin.execute("ALTER FUNCTION active_task_guard() OWNER TO p3_budget_guard")
        admin.execute("ALTER FUNCTION active_task_guard() SECURITY DEFINER")
        admin.execute("ALTER FUNCTION active_task_guard() SET search_path TO pg_catalog,p3_budget,pg_temp")
        admin.execute("REVOKE ALL ON FUNCTION active_task_guard() FROM PUBLIC")
    return report,passwords

def authenticate(root,bin_dir):
    import psycopg
    (root/"data/pg_hba.conf").write_text("local all crm_rehearsal reject\nlocal all all scram-sha-256\n")
    run_cmd(bin_dir/"pg_ctl","-D",root/"data","reload")
    for _ in range(40):
        try:
            with closing(PG.connect(root)):pass
        except psycopg.OperationalError:return
        time.sleep(.05)
    raise AssertionError("bootstrap still allowed")

def parity(s,pool):
    comparisons=0
    with pool.transaction(read_only=True) as p:
        r=PostgresApprovalRepository(p)
        assert B.pending_usage(s)==B.pending_usage(p,repository=r)
        for uid in (None,"u1","u2","u3","unknown"):
            assert B.snapshot(s,owner_user_id=uid)==B.snapshot(p,owner_user_id=uid,repository=r)
            comparisons+=1
        for channel in ("email","whatsapp"):
            for cid,owner in ((None,None),("a",None),("b","u1"),("c",None),("d",None),("missing",None),("b","u2")):
                assert B.check(s,channel,customer_id=cid,owner_user_id=owner)==B.check(p,channel,customer_id=cid,owner_user_id=owner,repository=r)
                comparisons+=1
    return comparisons

def change(s,config,mode,caps):
    expected=C.update(s,"fixture-admin",mode,caps)
    last=expected["history"][-1]["at"] if expected["history"] else STAMP
    with config.transaction() as p:
        actual=PostgresApprovalRepository(p).update_config("fixture-admin",mode,caps,stamp=last)
        assert actual==expected,(actual,expected)

def run(root,admin,s,bin_dir,*,source_path=None):
    report,passwords=setup(admin,s,source_path=source_path);authenticate(root,bin_dir)
    with RuntimePool(root,WORKER,passwords[WORKER],max_size=4,max_waiting=16) as pool, RuntimePool(root,ADMIN,passwords[ADMIN],max_size=2) as config:
        # Exercise the connection/lock contract only using the existing
        # internal test role. No Provider access or new grants.
        worker_session_checks=0
        with pool.procurement_worker_session() as lease:
            assert lease is not None;worker_session_checks+=1
            with lease.transaction() as p:
                pid=p.execute("SELECT pg_backend_pid()").fetchone()[0]
                assert p.execute("SHOW transaction_isolation").fetchone()[0]=="read committed";worker_session_checks+=1
                try:
                    with lease.transaction():pass
                except RuntimeError:worker_session_checks+=1
                else:raise AssertionError("Nested worker transaction accepted")
            assert admin.execute("SELECT state FROM pg_stat_activity WHERE pid=%s",(pid,)).fetchone()[0]=="idle";worker_session_checks+=1
            with pool.procurement_worker_session() as other:
                assert other is None;worker_session_checks+=1
            with lease.transaction(read_only=True) as p:
                assert p.execute("SELECT pg_backend_pid()").fetchone()[0]==pid;worker_session_checks+=1
                assert p.execute("SHOW transaction_read_only").fetchone()[0]=="on";worker_session_checks+=1
                assert p.execute("SHOW transaction_isolation").fetchone()[0]=="repeatable read";worker_session_checks+=1
            try:
                with lease.transaction():raise ValueError("fixture rollback")
            except ValueError:worker_session_checks+=1
            with pool.procurement_worker_session() as other:
                assert other is None;worker_session_checks+=1
        try:
            with lease.transaction():pass
        except RuntimeError:worker_session_checks+=1
        else:raise AssertionError("Released worker session reused")
        try:
            with pool.procurement_worker_session() as other:
                assert other is not None;worker_session_checks+=1
                raise ValueError("fixture exit")
        except ValueError:pass
        with pool.procurement_worker_session() as other:
            assert other is not None;worker_session_checks+=1
        from postgres_runtime_pool import PROCUREMENT_WORKER_LOCK
        assert admin.execute("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=0 AND objid=%s",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0]==0;worker_session_checks+=1
        import psycopg
        with pool.procurement_worker_session() as lost:
            assert lost is not None
            with lost.transaction() as p:
                lost_pid=p.execute("SELECT pg_backend_pid()").fetchone()[0]
            assert admin.execute("SELECT pg_terminate_backend(%s,5000)",(lost_pid,)).fetchone()[0]
            # Connection loss in a transaction gap must never borrow a
            # replacement connection for this same logical Worker run.
            try:
                with lost.transaction():raise AssertionError("Lost session executed work")
            except psycopg.OperationalError:worker_session_checks+=1
            else:raise AssertionError("Lost session accepted a transaction")
            try:
                with lost.transaction():raise AssertionError("Lost session executed work again")
            except RuntimeError:worker_session_checks+=1
            else:raise AssertionError("Lost session was reused")
        with pool.procurement_worker_session() as next_run:
            assert next_run is not None
            with next_run.transaction() as p:
                assert p.execute("SELECT pg_backend_pid()").fetchone()[0]!=lost_pid
            worker_session_checks+=1
        # The general multi-transaction lease shares the procurement
        # transaction contract, without introducing a session-wide lock.
        from postgres_runtime_pool import OutcomeUnknown
        from qev_repository import QEVRepository,QEV_ADMISSION_LOCK
        generic_session_checks=0
        with pool.worker_session() as lease:
            with lease.transaction() as p:
                pid=p.execute("SELECT pg_backend_pid()").fetchone()[0]
                assert p.execute("SHOW transaction_isolation").fetchone()[0]=="read committed";generic_session_checks+=1
                QEVRepository(p,dialect="postgresql").admission_lock()
                with pool.worker_session() as other:
                    with other.transaction() as q:
                        assert q.execute("SELECT pg_backend_pid()").fetchone()[0]!=pid;generic_session_checks+=1
                        assert not q.execute("SELECT pg_try_advisory_xact_lock(%s)",(QEV_ADMISSION_LOCK,)).fetchone()[0];generic_session_checks+=1
                try:
                    with lease.transaction():pass
                except RuntimeError:generic_session_checks+=1
                else:raise AssertionError("Nested generic worker transaction accepted")
            assert admin.execute("SELECT state FROM pg_stat_activity WHERE pid=%s",(pid,)).fetchone()[0]=="idle";generic_session_checks+=1
            with pool.worker_session() as other:
                with other.transaction() as q:
                    assert q.execute("SELECT pg_try_advisory_xact_lock(%s)",(QEV_ADMISSION_LOCK,)).fetchone()[0];generic_session_checks+=1
            with lease.transaction(read_only=True) as p:
                assert p.execute("SELECT pg_backend_pid()").fetchone()[0]==pid;generic_session_checks+=1
                assert tuple(p.execute("SELECT current_setting('transaction_isolation'),current_setting('transaction_read_only')").fetchone())==("repeatable read","on");generic_session_checks+=1
            try:
                with lease.transaction():raise ValueError("fixture rollback")
            except ValueError:generic_session_checks+=1
            with lease.transaction() as p:
                assert p.execute("SELECT pg_backend_pid()").fetchone()[0]==pid;generic_session_checks+=1
            # Terminate before commit to trigger the existing unknown-commit
            # classifier; the lease cannot continue on any backend.
            try:
                with lease.transaction() as p:
                    assert admin.execute("SELECT pg_terminate_backend(%s,5000)",(pid,)).fetchone()[0]
            except OutcomeUnknown:generic_session_checks+=1
            else:raise AssertionError("Lost commit did not fail closed")
            try:
                with lease.transaction():pass
            except RuntimeError:generic_session_checks+=1
            else:raise AssertionError("Invalid worker lease reused")
        try:
            with lease.transaction():pass
        except RuntimeError:generic_session_checks+=1
        else:raise AssertionError("Released worker lease reused")
        with pool.worker_session() as lease:
            with lease.transaction() as p:
                assert p.execute("SELECT pg_backend_pid()").fetchone()[0]!=pid;generic_session_checks+=1
        print(json.dumps({"generic_worker_session_checks":generic_session_checks}),flush=True)
        from postgres_runtime_pool import PROCUREMENT_BUDGET_LOCK
        budget_lock_checks=0
        with pool.worker_session() as lease:
            with lease.transaction(read_only=True) as p:
                assert not PostgresApprovalRepository(p).configured();budget_lock_checks+=1
            with C.procurement_lock(p,"u1",session=lease) as acquired:
                assert acquired;budget_lock_checks+=1
                assert admin.execute("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=0 AND objid=%s",(PROCUREMENT_BUDGET_LOCK,)).fetchone()[0]==0;budget_lock_checks+=1
            try:
                with C.procurement_lock(p,"u1"):pass
            except RuntimeError:budget_lock_checks+=1
            else:raise AssertionError("PG budget lock silently fell back")
        # Toggle only the synthetic config fixture; restore before parity.
        with admin.transaction():
            admin.execute("UPDATE p3_budget.approval_runtime_config SET configured=true WHERE id=1")
        try:
            with pool.worker_session() as lease, pool.worker_session() as competitor:
                with lease.transaction() as p:
                    pid=p.execute("SELECT pg_backend_pid()").fetchone()[0]
                with competitor.transaction() as q:pass
                with C.procurement_lock(p,"u1",session=lease) as acquired:
                    assert acquired;budget_lock_checks+=1
                    with C.procurement_lock(q,"u2",session=competitor) as other:
                        assert not other;budget_lock_checks+=1
                    with lease.transaction(read_only=True) as same:
                        assert same.execute("SELECT pg_backend_pid()").fetchone()[0]==pid;budget_lock_checks+=1
                    try:
                        with C.procurement_lock(p,"u1",session=lease):pass
                    except RuntimeError:budget_lock_checks+=1
                    else:raise AssertionError("Nested budget lock accepted")
                    try:
                        with C.procurement_lock(q,"u1",session=lease):pass
                    except RuntimeError:budget_lock_checks+=1
                    else:raise AssertionError("Wrong connection accepted")
                with C.procurement_lock(q,"u2",session=competitor) as acquired:
                    assert acquired;budget_lock_checks+=1
                    try:
                        with competitor.transaction():raise ValueError("fixture rollback")
                    except ValueError:pass
                    with C.procurement_lock(p,"u1",session=lease) as other:
                        assert not other;budget_lock_checks+=1
                try:
                    with C.procurement_lock(p,"u1",session=lease) as acquired:
                        assert acquired
                        raise ValueError("fixture exit")
                except ValueError:budget_lock_checks+=1
                with C.procurement_lock(q,"u2",session=competitor) as acquired:
                    assert acquired;budget_lock_checks+=1
            assert admin.execute("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=0 AND objid=%s",(PROCUREMENT_BUDGET_LOCK,)).fetchone()[0]==0;budget_lock_checks+=1
        finally:
            with admin.transaction():
                admin.execute("UPDATE p3_budget.approval_runtime_config SET configured=false WHERE id=1")
        print(json.dumps({"procurement_shared_budget_lock_checks":budget_lock_checks}),flush=True)
        import lanjing_procurement_contact_research_service as RESEARCH
        import prospect_research_continuity as CONT
        procurement_config_checks=0
        prospect_config_checks=0
        from postgres_worker_preflight import missing_prerequisites
        with pool.transaction(read_only=True) as p:
            missing=missing_prerequisites(p,"procurement")
            assert not any(x[0]=="approval_runtime_config" for x in missing)
            assert ("provider_call_audit","SELECT","task_name") in missing
            assert ("crm_procurement_research","UPDATE","status") in missing
            print(json.dumps({"procurement_worker_missing_prerequisites":missing}),flush=True)
        with pool.transaction() as p:
            try:missing_prerequisites(p,"procurement")
            except RuntimeError:pass
            else:raise AssertionError("Read-write preflight accepted")
        with pool.transaction(read_only=True) as p:
            assert RESEARCH._procurement_budget_config(p,store=PostgresApprovalRepository(p))==RESEARCH._procurement_budget_config(s)
            procurement_config_checks+=1
            assert CONT._budget_config(p,store=PostgresApprovalRepository(p))==CONT._budget_config(s)
            prospect_config_checks+=1
        comparisons=parity(s,pool)
        selection_capacity_checks=0
        with RuntimePool(root,WORKER,passwords[WORKER],max_size=1) as one:
            with one.transaction() as p:
                repo=PostgresApprovalRepository(p)
                try:B.pending_usage(p,repository=repo)
                except RuntimeError:pass
                else:raise AssertionError("unlocked RC report allowed")
                repo.lock()
                B.pending_usage(p,repository=repo)
            # Deterministic same-connection checkout after commit.
            with one.transaction() as p:
                assert p is repo.conn
                try:B.pending_usage(p,repository=repo)
                except RuntimeError:pass
                else:raise AssertionError("stale transaction lock reused")
        for em,wa in (("company","company"),("per_account","per_account"),("company","per_account"),("per_account","company")):
            modes={"email":em,"whatsapp":wa,"procurement_daily":"per_account","prospect_daily":"company"}
            change(s,config,modes,CAPS)
            comparisons+=parity(s,pool)
            with pool.transaction(read_only=True) as p:
                assert RESEARCH._procurement_budget_config(p,store=PostgresApprovalRepository(p))==RESEARCH._procurement_budget_config(s)
                procurement_config_checks+=1
                assert CONT._budget_config(p,store=PostgresApprovalRepository(p))==CONT._budget_config(s)
                prospect_config_checks+=1
                owners=["u2","u1","missing-owner"]
                store=PostgresApprovalRepository(p)
                assert RESEARCH._selection_capacity_owners(p,owners,post_enabled=True,repository=store)==RESEARCH._selection_capacity_owners(s,owners,post_enabled=True);selection_capacity_checks+=1
                assert RESEARCH._selection_capacity_owners(p,owners,post_enabled=False,repository=store)==[];selection_capacity_checks+=1
        change(s,config,"company",{**CAPS,"email":0})
        comparisons+=parity(s,pool)
        with pool.transaction(read_only=True) as p:
            assert RESEARCH._procurement_budget_config(p,store=PostgresApprovalRepository(p))==RESEARCH._procurement_budget_config(s)
            procurement_config_checks+=1
            assert CONT._budget_config(p,store=PostgresApprovalRepository(p))==CONT._budget_config(s)
            prospect_config_checks+=1
            assert RESEARCH._selection_capacity_owners(p,["u1","u2"],post_enabled=True,repository=PostgresApprovalRepository(p))==[];selection_capacity_checks+=1
        print(json.dumps({"selection_capacity_checks":selection_capacity_checks}),flush=True)
        with pool.transaction() as p:
            r=PostgresApprovalRepository(p)
            try:RESEARCH._procurement_budget_config(p,store=r)
            except RuntimeError:procurement_config_checks+=1
            else:raise AssertionError("Unlocked configuration read")
            r.lock()
            assert RESEARCH._procurement_budget_config(p,store=r)==RESEARCH._procurement_budget_config(s)
            procurement_config_checks+=1
        # The existing approval role is deliberately not authorized to read
        # Provider audit rows. Do not extend its grants for this rehearsal.
        from provider_audit_repository import ProviderAuditRepository
        import psycopg
        try:
            with pool.transaction(read_only=True) as p:
                RESEARCH._provider_research_budget(p,STAMP,repository=ProviderAuditRepository(p,dialect="postgresql"))
        except psycopg.errors.InsufficientPrivilege:procurement_config_checks+=1
        else:raise AssertionError("Provider audit permissions unexpectedly expanded")
        change(s,config,"per_account",{**CAPS,"email":30,"whatsapp":30})
        for stmt,cid,eid,channel in ((D.FOLLOWUP,"a","fixture-followup","email"),(D.REPLY,"a","fixture-reply","email"),(D.WHATSAPP,"b","fixture-wa","whatsapp")):
            fields=row_fields(stmt,eid,cid)
            s.execute("BEGIN IMMEDIATE")
            B.require_slot(s,channel,customer_id=cid)
            persist(s,stmt,fields);s.commit()
            with pool.transaction() as p:
                B.require_slot(p,channel,customer_id=cid,repository=PostgresApprovalRepository(p))
                persist(p,stmt,fields,True)
            table="whatsapp_outbox" if channel=="whatsapp" else "email_outbox"
            cols=",".join(stmt.parameters)
            a=s.execute("SELECT "+cols+" FROM "+table+" WHERE id=?",(eid,)).fetchone()
            b=admin.execute("SELECT "+cols+" FROM p3_budget."+table+" WHERE id=%s",(eid,)).fetchone()
            assert tuple(a)==tuple(b)
        comparisons+=parity(s,pool)
        for eid,uid,n in (("e2","u2",0),("e2","u1",1),("e2","u1",0),("e8","u1",0)):
            s.execute("BEGIN IMMEDIATE")
            assert D.review_hold_cas(s,email_id=eid,uid=uid,held=True,stamp=STAMP)==n
            s.commit()
            with pool.transaction() as p:
                PostgresApprovalRepository(p).lock()
                sql,args=D.HOLD.bind(dict(new=STAMP,stamp=STAMP,id=eid,uid=uid,held=1),dialect="postgresql")
                assert p.execute(sql,args).rowcount==n
        comparisons+=parity(s,pool)
        with pool.transaction(read_only=True) as p:
            baseline=B.pending_usage(p,repository=PostgresApprovalRepository(p))["company"]["email"]
        change(s,config,"company",{**CAPS,"email":baseline+5})
        def attempt(i):
            try:
                with pool.transaction() as p:
                    cid="a" if i%2==0 else "b"
                    B.require_slot(p,"email",customer_id=cid,repository=PostgresApprovalRepository(p))
                    persist(p,D.FOLLOWUP,row_fields(D.FOLLOWUP,"pressure-"+str(i),cid),True)
                return "admitted"
            except B.ApprovalBudgetExceeded:return "cap"
        with ThreadPoolExecutor(max_workers=8) as ex:results=list(ex.map(attempt,range(24)))
        assert results.count("admitted")==5 and results.count("cap")==19
        with pool.transaction(read_only=True) as p:
            assert B.pending_usage(p,repository=PostgresApprovalRepository(p))["company"]["email"]==baseline+5
        # Individual cap concurrency: set per-owner cap to exact current
        # maximum plus three, then compare predicted slots with real commits.
        with pool.transaction(read_only=True) as p:
            usage=B.pending_usage(p,repository=PostgresApprovalRepository(p))
        counts={u:usage["owners"].get(u,{}).get("email",0) for u in ("u1","u2")}
        cap=max(counts.values())+3
        with config.transaction() as p:
            PostgresApprovalRepository(p).update_config("fixture-admin","per_account",{**CAPS,"email":cap})
        with ThreadPoolExecutor(max_workers=8) as ex:personal=list(ex.map(attempt,range(100,124)))
        expected=sum(cap-n for n in counts.values())
        assert personal.count("admitted")==expected
        with pool.transaction(read_only=True) as p:
            usage=B.pending_usage(p,repository=PostgresApprovalRepository(p))
            assert all(usage["owners"][u]["email"]==cap for u in counts)
        # Failed draft transaction cannot permanently consume a slot.
        with config.transaction() as p:
            PostgresApprovalRepository(p).update_config("fixture-admin","per_account",{**CAPS,"email":cap+1})
        try:
            with pool.transaction() as p:
                B.require_slot(p,"email",customer_id="a",repository=PostgresApprovalRepository(p))
                persist(p,D.FOLLOWUP,row_fields(D.FOLLOWUP,"rollback-draft","a"),True)
                raise ValueError("rollback")
        except ValueError:pass
        with pool.transaction(read_only=True) as p:
            assert B.pending_usage(p,repository=PostgresApprovalRepository(p))["owners"]["u1"]["email"]==cap
        started=threading.Event()
        with ThreadPoolExecutor(max_workers=1) as ex:
            with config.transaction() as p:
                PostgresApprovalRepository(p).update_config("fixture-admin","company",{**CAPS,"email":0})
                def pending():
                    started.set()
                    return attempt(99)
                future=ex.submit(pending)
                assert started.wait(2);time.sleep(.1);assert not future.done()
            assert future.result(timeout=5)=="cap"
        import psycopg
        denials=0
        for stmt in ("UPDATE approval_runtime_config SET configured=false",
                     "UPDATE email_outbox SET approval_status='approved' WHERE id='e1'",
                     "UPDATE email_outbox SET status='sending' WHERE id='e1'",
                     "SELECT credential_ref FROM crm_users",
                     "INSERT INTO email_outbox(id,customer_id,status,approval_status) VALUES('bad-approved','a','approved','approved')",
                     "INSERT INTO whatsapp_outbox(id,customer_id,recipient_name,phone_e164,message,send_at_beijing,content_hash,status,approval_status) VALUES('bad-sent','a','F','+12025550100','F','2026-12-01 10:00:00','hash','sent','approved')"):
            try:
                with pool.transaction() as p:p.execute(stmt)
            except psycopg.errors.InsufficientPrivilege:denials+=1
            else:raise AssertionError("unexpected permission")
        assert denials==6
        with pool.transaction() as p:
            # Resume stays fail-closed until recipient/QEV safety policy is
            # fully ported. RLS makes held rows invisible to UPDATE.
            assert p.execute("UPDATE email_outbox SET review_held_at=NULL WHERE id='e2'").rowcount==0
        with config.transaction(read_only=True) as p:before=PostgresApprovalRepository(p).config()
        try:
            with config.transaction() as p:
                PostgresApprovalRepository(p).update_config("fixture-admin","per_account",CAPS)
                raise ValueError("rollback")
        except ValueError:pass
        with config.transaction(read_only=True) as p:assert PostgresApprovalRepository(p).config()==before
        print(json.dumps(dict(mapped_tables=report["ordinary_tables"],full_response_comparisons=comparisons,
            procurement_config_checks=procurement_config_checks,prospect_config_checks=prospect_config_checks,worker_session_checks=worker_session_checks,
            draft_insert_contracts=3,hold_cas_cases=4,concurrent_attempts=24,admitted=5,cap_rejections=19,
            personal_attempts=24,personal_admitted=expected,personal_final_each=cap,draft_rollback=True,
            config_lock_serialized=True,config_history_rollback=True,permissions_denied=denials,resume_fail_closed=True,stale_transaction_lock_refused=True,production_rows=0)),flush=True)

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--bin",type=Path,required=True);ap.add_argument("--schema-source",type=Path);a=ap.parse_args()
    if not __debug__:ap.error("assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:
        with tempfile.TemporaryDirectory(prefix="budget-fixture-",dir=root) as tmp,patch.dict(os.environ,{"CRM_NATIVE_EMPLOYEE_ROUTING":"0","CRM_ACTIVE_COMPANY":"FIXTURE","CRM_DB":str(Path(tmp)/"db.sqlite")}):
            with closing(db.get_conn(str(Path(tmp)/"db.sqlite"))) as s:
                db.init_db(s);fixtures(s)
                run(root,admin,s,a.bin,source_path=a.schema_source)

if __name__=="__main__":main()
