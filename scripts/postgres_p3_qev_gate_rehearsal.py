"""Real isolated PG role: same-transaction QEV evidence and durable replay."""
import argparse
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime
import json
import hashlib
import os
from pathlib import Path
import secrets
from unittest.mock import patch

from postgres_p3_qev_role_rehearsal import (cluster, PG, verify_shape, source_catalog,
    install_fixture_role, GRANTS, SCHEMA, STAMP, open_runtime)
from postgres_qev_gate import QEVEvidence, ROLE, READS, replay_intents
from postgres_worker_preflight import missing_prerequisites
from postgres_runtime_pool import OutcomeUnknown
from qev_repository import QEVRepository
import qev_durable_intents as I
import quickemailverification_service as Q
import approval_evidence_repository as E
import db




def run(admin, root, source):
    from psycopg import errors
    from customer_intake import HOLD
    report = verify_shape(admin, extended=True, schema=SCHEMA, keep=True, source_path=source)
    contract, _, _ = source_catalog(source_path=source)
    contract["active_task_reservations"] = [
        {"name": "task_id", "type": "text", "pk": 1, "notnull": True},
        {"name": "channel", "type": "text", "pk": 0, "notnull": True},
        {"name": "outbox_id", "type": "text", "pk": 0, "notnull": True},
    ]
    grants = deepcopy(GRANTS)
    grants["crm_qev_verifications"]["INSERT"] += ",reason,checked_at"
    grants.update({table: {"SELECT": cols} for table, cols in READS.items()})
    password = secrets.token_urlsafe(32)
    install_fixture_role(admin, root, password, role=ROLE, grants=grants)
    checks = 0
    labels = ("new", "history", "invalid", "official", "card", "uncertain", "changed", "dnc", "intake", "intake-done", "retry", "cooldown", "bounced", "reply", "rollback")
    def addr(label): return label + "@gate.example"
    def cid(label): return "CUS-FIX-" + label
    def contact(label): return "CON-FIX-" + label
    def intent(label, email=None):
        return {"email": email or addr(label), "customer_id": cid(label), "contact_id": contact(label)}
    def seed(c, marker):
        def insert(table, data):
            c.execute("INSERT INTO "+table+" ("+",".join(data)+") VALUES ("+",".join([marker]*len(data))+")",tuple(data.values()))
        insert("crm_users",dict(id="usr_gate_fixture",username="gate_fixture",display_name="Fixture",role="sales"))
        for label in labels:
            intake = label.startswith("intake")
            insert("customers",dict(id=cid(label),name=label,excluded=int(intake),source_primary="Customer Intake" if intake else "fixture",status="待背调",exclude_reason=HOLD if intake else None))
            insert("contacts",dict(id=contact(label),customer_id=cid(label),name="Fixture Buyer",email=addr(label),verify_result="通过",email_mx=1,verified_at=STAMP,is_do_not_send=int(label=="dnc"),
                source="Agent官网研究:fixture" if label=="official" else "Customer Intake business card:INT-FIX" if label=="card" else "fixture",
                notes="Source excerpt: "+addr(label) if label=="official" else ""))
            if intake:
                insert("crm_intake_trial_jobs",dict(customer_id=cid(label),contact_id=contact(label),stage="qev_wait" if label=="intake" else "done",next_attempt_at=STAMP,updated_at=STAMP))
        insert("crm_customer_intake",dict(id="INT-FIX",owner_user_id="usr_gate_fixture",request_key="fixture-card",updated_at=STAMP,customer_id=cid("card"),status="created_hold",source="business_card",created_at=STAMP,notes="历史展会名片\n候选联系人：姓名：Fixture Buyer；邮箱："+addr("card")))
        insert("email_outbox",dict(id="EML-FIX",customer_id=cid("history"),to_addr=addr("history"),status="sent",sent_at=STAMP,smtp_message_id="<fixture@gate.example>",smtp_status="sent",delivery_status="smtp_accepted_all"))
        insert("email_temporary_delivery_failures",dict(id="TEMP-FIX",recipient=addr("cooldown"),status_code="4.2.2",occurred_at=STAMP,imap_folder="INBOX",imap_uid="1",created_at=STAMP))
        insert("email_outbox",dict(id="EML-BOUNCE",customer_id=cid("bounced"),to_addr=addr("bounced"),status="sent",sent_at="2026-11-29 09:00:00",smtp_message_id="<bounce@gate.example>",smtp_status="sent",delivery_status="smtp_accepted_all"))
        insert("email_inbound",dict(id="IN-FIX",customer_id=cid("reply"),from_addr=addr("reply"),kind="reply",match_status="applied",received_at_bj=STAMP,message_id="<reply@gate.example>",imap_folder="INBOX",imap_uid="3"))
        insert("email_bounces",dict(id="BOUNCE-FIX",recipient=addr("bounced"),imap_folder="INBOX",imap_uid="2",match_status="applied",bounced_at=STAMP))
        for label in ("invalid","official","card","uncertain"):
            insert("crm_qev_verifications",dict(email=addr(label),status="blocked" if label=="invalid" else "uncertain",verdict="invalid" if label=="invalid" else "valid",safe_to_send=0,accept_all=0 if label=="card" else 1,role_email=1 if label=="card" else 0,disposable=0,checked_at=STAMP,updated_at=STAMP))
        insert("crm_qev_verifications",dict(email=addr("retry"),status="retry",updated_at=STAMP))
        insert("crm_qev_api_audit",dict(email=addr("retry"),requested_at="2026-11-29 10:00:00",result="retry",reason="api_timeout"))
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
        seed(admin,"%s")
    folder = root/"qev-intents"
    folder.mkdir(mode=0o700)
    with closing(db.get_conn(str(root/"qev-gate.sqlite"))) as local:
        db.init_db(local)
        Q.ensure_schema(local)
        seed(local,"?")
        local.commit()
        with patch.dict(os.environ, {"CRM_DB_ENGINE":"postgresql",Q.KEY_ENV:"synthetic-only"}), patch.object(Q,"required",return_value=True), patch.object(Q,"_now",return_value=datetime.fromisoformat(STAMP)), open_runtime(
                postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=contract,max_size=2) as pool:
            with pool.transaction(read_only=True) as c:
                e=QEVEvidence(c)
                assert missing_prerequisites(c,"qev")==[]
                assert missing_prerequisites(c,"qev_gate")==[]
                checks+=1
                checks+=1
                for label in ("history","invalid","official","card","uncertain","reply"):
                    row=e.qev(addr(label))
                    a=Q._gate_existing_decision(c,addr(label),row,customer_id=cid(label),contact_id=contact(label),now=STAMP,repository=e)
                    b=Q._gate_existing_decision(local,addr(label),E.EvidenceRepository(local).qev(addr(label)),customer_id=cid(label),contact_id=contact(label),now=STAMP)
                    assert a==b,(label,a,b)
                    assert a[0]["allowed"]==(label in ("history","official","card","reply")),(label,a)
                    checks+=2
                from temporary_delivery_policy import cooldown
                assert cooldown(c,addr("cooldown"),STAMP,repository=e)==cooldown(local,addr("cooldown"),STAMP)
                checks+=1
                assert Q.historical_reachability(c,addr("bounced"),repository=e) is None
                checks+=1
                assert Q.historical_reachability(c,addr("reply"),customer_id=cid("new"),repository=e) is None
                checks+=1
                assert Q._contact_evidence(c,addr("official"),cid("new"),contact("official"),repository=e)[1]=="contact_missing_or_ambiguous"
                checks+=1
                try:e.execute(E.OUTBOX,eid="EML-FIX")
                except PermissionError:checks+=1
                else:raise AssertionError("Approval query exposed")
                try:E.EvidenceRepository(c,dialect="postgresql")
                except PermissionError:checks+=1
                else:raise AssertionError("Approval evidence identity accepted")
                repo=QEVRepository(c,dialect="postgresql")
                assert Q._current_retry_relevant(c,addr("retry"),repository=repo)
                checks+=1
                assert Q._current_retry_relevant(c,addr("intake"),repository=repo)
                checks+=1
                assert not Q._current_retry_relevant(c,addr("intake-done"),repository=repo)
                checks+=1
            def write_intent(d):
                raw=json.dumps(d,sort_keys=True,separators=(",",":")).encode()
                path=folder/(hashlib.sha256(raw).hexdigest()+".json")
                path.write_bytes(raw)
                return path
            for label in labels[:-1]:
                write_intent(intent(label,"old@gate.example" if label=="changed" else None))
            (folder/"malformed.json").write_text("{")
            (folder/"symlink.json").symlink_to(folder/"new.json")
            with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")), patch.object(Q,"_default_transport",side_effect=AssertionError("Provider called")):
                assert replay_intents(pool,configured_path=folder)==len(labels)-1
                checks+=1
            assert sorted(p.name for p in folder.iterdir())==["malformed.json","symlink.json"]
            checks+=1
            with pool.transaction(read_only=True) as c:
                e=QEVEvidence(c)
                for label in ("new","intake"):
                    assert e.qev(addr(label))["status"]=="queued";checks+=1
                for label in ("changed","dnc","intake-done","cooldown","rollback"):
                    assert e.qev(addr(label)) is None;checks+=1
                assert e.qev(addr("history"))["status"]=="historical_reachable";checks+=1
                assert e.qev(addr("history"))["verdict"] is None;checks+=1
                assert e.qev(addr("reply"))["reason"]=="actual_customer_reply:IN-FIX";checks+=1
                assert e.qev(addr("invalid"))["verdict"]=="invalid";checks+=1
                assert e.qev(addr("retry"))["status"]=="retry";checks+=1
                assert QEVRepository(c,dialect="postgresql").query("daily_used","2026-11-29 00:00:00").fetchone()[0]==1;checks+=1
            # Rollback/unknown commit: preserve files; next confirmed replay is idempotent.
            path=write_intent(intent("rollback"))
            class FaultPool:
                def __init__(self,unknown):self.unknown=unknown
                @contextmanager
                def transaction(self):
                    with pool.transaction() as c:
                        yield c
                        if not self.unknown:raise RuntimeError("fixture rollback")
                    raise OutcomeUnknown("fixture lost commit acknowledgement")
            for unknown in (False,True):
                try:replay_intents(FaultPool(unknown),configured_path=folder)
                except (RuntimeError,OutcomeUnknown):assert path.exists();checks+=1
                else:raise AssertionError("Fault consumed intent")
                with pool.transaction(read_only=True) as c:
                    row=QEVEvidence(c).qev(addr("rollback"))
                    assert (row is not None)==unknown
                    checks+=1
            assert replay_intents(pool,configured_path=folder)==1 and not path.exists();checks+=1
            with admin.transaction():
                admin.execute("REVOKE SELECT (last_bounce_at) ON p3_prospect.email_outbox FROM p3_qev_worker")
            with pool.transaction(read_only=True) as c:
                assert missing_prerequisites(c,"qev_gate")==[("email_outbox","SELECT","last_bounce_at")]
                checks+=1
            path=write_intent(intent("history"))
            try:replay_intents(pool,configured_path=folder)
            except errors.InsufficientPrivilege:assert path.exists();checks+=1
            else:raise AssertionError("Missing evidence privilege consumed intent")
            with admin.transaction():
                admin.execute("GRANT SELECT (last_bounce_at) ON p3_prospect.email_outbox TO p3_qev_worker")
            assert replay_intents(pool,configured_path=folder)==1 and not path.exists();checks+=1
            for sql in ("SELECT * FROM email_outbox","SELECT * FROM contacts","SELECT * FROM products",
                        "UPDATE contacts SET email='changed@gate.example'","UPDATE email_outbox SET status='sent'",
                        "UPDATE crm_intake_trial_jobs SET stage='done'","DELETE FROM crm_qev_api_evidence"):
                try:
                    with pool.transaction() as c:c.execute(sql)
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Unexpected privilege: "+sql)
            # Original document requires actual cross-process consumption,
            # not just two connections in the same interpreter.
            import subprocess,sys,time
            cross=root/"cross-process-intents"
            cross.mkdir(mode=0o700)
            with admin.transaction():
                admin.execute("INSERT INTO p3_prospect.customers(id,name) VALUES('cross-intent-customer','Synthetic intent fixture')")
                admin.execute("INSERT INTO p3_prospect.contacts(id,customer_id,email,source) VALUES('cross-intent-contact','cross-intent-customer','cross@fixture.invalid','fixture')")
            try:
                with pool.transaction() as c:
                    repo=QEVRepository(c,dialect="postgresql")
                    I.remember(c,"cross@fixture.invalid","cross-intent-customer","cross-intent-contact",repository=repo,configured_path=cross)
                    raise RuntimeError("fixture caller rollback")
            except RuntimeError as exc:assert str(exc)=="fixture caller rollback"
            assert len(list(cross.glob("*.json")))==1;checks+=1
            child="""import json,os,sys
from pathlib import Path
from unittest.mock import patch
from datetime import datetime
import quickemailverification_service as Q
import db
from database_runtime_factory import open_runtime
from postgres_qev_gate import ROLE,replay_intents
args=json.load(sys.stdin)
root=Path(args['root'])
assert (root/'REHEARSAL_ONLY').is_file()
with patch.object(Q,'required',return_value=True),patch.object(Q,'_now',return_value=datetime.fromisoformat(args['stamp'])),patch.object(db,'get_conn',side_effect=AssertionError('SQLite fallback')),patch.object(Q,'_default_transport',side_effect=AssertionError('Provider called')),open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=args['password'],postgres_schema_contract=args['contract'],max_size=1) as pool:
    (root/('cross-ready-'+args['index'])).touch()
    print(replay_intents(pool,configured_path=root/'cross-process-intents'),flush=True)
"""
            children=[]
            try:
                with pool.transaction() as c:
                    QEVRepository(c,dialect="postgresql").admission_lock()
                    for index in ("1","2"):
                        env={**os.environ,"PYTHONPATH":str(Path(__file__).resolve().parents[1]/"server")+os.pathsep+os.environ.get("PYTHONPATH","")}
                        process=subprocess.Popen([sys.executable,"-c",child],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env)
                        children.append(process)
                        process.stdin.write(json.dumps({"root":str(root),"password":password,"contract":contract,"stamp":STAMP,"index":index}))
                        process.stdin.close()
                        process.stdin=None
                    deadline=time.monotonic()+10
                    while not all((root/("cross-ready-"+n)).exists() for n in ("1","2")) and time.monotonic()<deadline:time.sleep(.02)
                    assert all((root/("cross-ready-"+n)).exists() for n in ("1","2")),"Cross-process ready barrier failed"
                    checks+=1
                results=[]
                for process in children:
                    out,err=process.communicate(timeout=15)
                    assert process.returncode==0,err
                    results.append(int(out.strip()))
                assert all(n in (0,1) for n in results) and sum(results)>=1;checks+=1
                assert not list(cross.glob("*.json"));checks+=1
                with admin.transaction():
                    assert admin.execute("SELECT count(*) FROM p3_prospect.crm_qev_verifications WHERE email='cross@fixture.invalid' AND status='queued'").fetchone()[0]==1;checks+=1
                    assert admin.execute("SELECT count(*) FROM p3_prospect.crm_qev_api_audit WHERE email='cross@fixture.invalid'").fetchone()[0]==0;checks+=1
                    admin.execute("DELETE FROM p3_prospect.crm_qev_verifications WHERE email='cross@fixture.invalid'")
            finally:
                for process in children:
                    if process.poll() is None:process.kill();process.wait()
            from postgres_qev_worker import run_isolated
            # Identical fresh pending drafts in both engines. Excluded/held/sent
            # drafts are not seeded. Only the target is processed per invocation.
            worker_labels=("paid","nomx","dns-error","timeout","quota","budget","held","excluded","sent","crash","concurrent","new-proof","denied","stale-dns","receipt-crash","receipt-commit","receipt-corrupt")
            def seed_worker(c,marker):
                for label in worker_labels:
                    address=label+"@"+label+".example.invalid"
                    c.execute("INSERT INTO customers(id,name,excluded) VALUES("+",".join([marker]*3)+")",
                        ("WORK-"+label,label,int(label=="excluded")))
                    c.execute("INSERT INTO email_outbox(id,customer_id,to_addr,status,review_held_at,sent_at) VALUES("+",".join([marker]*6)+")",
                        ("WORK-"+label,"WORK-"+label,address,"awaiting_approval",STAMP if label=="held" else None,STAMP if label=="sent" else None))
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                seed_worker(admin,"%s")
            seed_worker(local,"?")
            local.commit()
            worker_checks=0
            def address(label):return label+"@"+label+".example.invalid"
            local_path=root/"qev-gate.sqlite"
            def sqlite_run(**kw):
                with patch.dict(os.environ,{"CRM_DB_ENGINE":"sqlite"}):
                    conn=db.get_conn(str(local_path))
                    with patch.object(db,"get_conn",return_value=conn):
                        return Q.run_background(**kw)
            def row_pg(label):
                with pool.transaction(read_only=True) as c:
                    return dict(QEVEvidence(c).qev(address(label)))
            def transport_for(label,pg):
                def transport(email,key):
                    # Check independent observer sees committed reservation.
                    if pg:
                        with admin.transaction():
                            row=admin.execute("SELECT status FROM p3_prospect.crm_qev_verifications WHERE email=%s",(email,)).fetchone()
                            assert row[0]=="verifying"
                    else:
                        assert local.execute("SELECT status FROM crm_qev_verifications WHERE email=?",(email,)).fetchone()[0]=="verifying"
                    if label=="timeout":raise TimeoutError()
                    if label=="quota":
                        from urllib.error import HTTPError
                        raise HTTPError("https://fixture.invalid",429,"fixture",{},None)
                    return {"success":True,"email":email,"result":"valid","safe_to_send":True,"accept_all":False,"disposable":False,"role":False,"reason":"fixture"}
                return transport
            # Both engines start with the same worker draft fixtures but earlier
            # gate fixtures differ; compare worker counters except seeded.
            for label,expected in (("paid","passed"),("nomx","mx_blocked"),("dns-error","mx_retry"),("timeout","retry")):
                def resolver(_):return ("none",0) if label=="nomx" else ("error",0) if label=="dns-error" else ("ok",1)
                kw=dict(limit=1,only_email=address(label),mx_resolver=resolver)
                sqlite_result=sqlite_run(**kw,transport=transport_for(label,False))
                with patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")),patch.object(Q,"_default_transport",side_effect=AssertionError("Real provider")):
                    pg_result=run_isolated(pool,configured_path=folder,**kw,transport=transport_for(label,True))
                assert {k:v for k,v in pg_result.items() if k!="seeded"}=={k:v for k,v in sqlite_result.items() if k!="seeded"},(label,pg_result,sqlite_result)
                worker_checks+=1
                actual=row_pg(label)
                expected_row=dict(local.execute("SELECT * FROM crm_qev_verifications WHERE email=?",(address(label),)).fetchone())
                assert actual==expected_row,(label,actual,expected_row)
                assert actual["status"]==expected
                worker_checks+=2
                if label=="paid":
                    assert pg_result["seeded"]==sqlite_result["seeded"]
                    worker_checks+=1
            with pool.transaction(read_only=True) as c:
                for label in ("held","excluded","sent"):
                    assert QEVEvidence(c).qev(address(label)) is None
                    worker_checks+=1
            # Quota cap is enforced after DNS, before paid claim.
            def no_paid(*_):raise AssertionError("Unexpected paid call")
            with patch.object(Q,"MAX_CALLS_PER_DAY",0):
                result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("budget"),mx_resolver=lambda _:("ok",1),transport=no_paid)
            assert result["api_calls"]==0 and row_pg("budget")["next_due_at"]=="2026-12-01 00:05:00"
            worker_checks+=1
            # Simulate lost result persistence after a committed paid claim.
            from postgres_qev_receipt import ReceiptStore
            with patch.object(ReceiptStore,"record",side_effect=RuntimeError("fixture result write failed")):
                try:run_isolated(pool,configured_path=folder,limit=1,only_email=address("crash"),mx_resolver=lambda _:("ok",1),transport=transport_for("crash",True))
                except RuntimeError:worker_checks+=1
                else:raise AssertionError("Result persistence failure swallowed")
            assert row_pg("crash")["status"]=="verifying"
            worker_checks+=1
            result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("crash"),mx_resolver=lambda _:("ok",1),transport=no_paid)
            assert result["api_calls"]==0
            worker_checks+=1
            # A second worker sees the committed DNS-only claim and cannot
            # reserve a second call, even while the first resolver is running.
            def concurrent_dns(_):
                with pool.transaction(read_only=True) as c:
                    assert QEVEvidence(c).qev(address("concurrent"))["status"]=="mx_checking"
                second=run_isolated(pool,configured_path=folder,limit=1,only_email=address("concurrent"),
                    mx_resolver=lambda _: (_ for _ in ()).throw(AssertionError("Duplicate DNS")),transport=no_paid)
                assert second["api_calls"]==0 and second["mx_passed"]==0 and second["mx_retry"]==0
                return "ok",1
            result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("concurrent"),mx_resolver=concurrent_dns,transport=transport_for("concurrent",True))
            assert result["verified"]==1 and row_pg("concurrent")["attempts"]==1
            worker_checks+=1
            # Evidence arriving during DNS is re-read before paid reservation.
            def new_proof(_):
                with admin.transaction():
                    admin.execute("INSERT INTO p3_prospect.email_inbound(id,customer_id,from_addr,kind,match_status,received_at_bj,message_id,imap_folder,imap_uid) VALUES(%s,%s,%s,'reply','applied',%s,%s,'INBOX','42')",
                        ("WORK-REPLY","WORK-new-proof",address("new-proof"),STAMP,"<new-proof@fixture.invalid>"))
                return "ok",1
            result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("new-proof"),mx_resolver=new_proof,transport=no_paid)
            assert result["api_calls"]==0 and row_pg("new-proof")["status"]=="historical_reachable"
            worker_checks+=1
            # A real second Worker reclaims expired DNS while the first
            # resolver is still active. Its interrupted new lease stays
            # authoritative; late no-MX must not overwrite it or cache.
            from datetime import timedelta
            later=datetime.fromisoformat(STAMP)+timedelta(minutes=16)
            later_stamp=later.strftime("%Y-%m-%d %H:%M:%S")
            def stale_dns(_):
                with patch.object(Q,"_now",return_value=later):
                    try:
                        run_isolated(pool,configured_path=folder,limit=1,only_email=address("stale-dns"),
                            mx_resolver=lambda _:(_ for _ in ()).throw(KeyboardInterrupt("fixture DNS worker exit")),transport=no_paid)
                    except KeyboardInterrupt:pass
                    else:raise AssertionError("New DNS lease did not run")
                return "none",0
            result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("stale-dns"),mx_resolver=stale_dns,transport=no_paid)
            assert result["api_calls"]==0 and result["mx_blocked"]==0 and result["mx_retry"]==0;worker_checks+=1
            assert row_pg("stale-dns")["status"]=="mx_checking" and row_pg("stale-dns")["updated_at"]==later_stamp;worker_checks+=1
            with admin.transaction():
                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_qev_mx_domains WHERE domain='stale-dns.example.invalid'").fetchone();worker_checks+=1
                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_qev_mx_audit WHERE email=%s",(address("stale-dns"),)).fetchone();worker_checks+=1
                wrong=admin.execute("SELECT id FROM p3_prospect.crm_qev_api_audit WHERE email=%s",(address("paid"),)).fetchone()[0]
                right=admin.execute("SELECT id FROM p3_prospect.crm_qev_api_audit WHERE email=%s",(address("crash"),)).fetchone()[0]
            # The exact paid attempt, not just verifying status, is the
            # authority for settling. Another address/duplicate cannot write.
            status,reason,evidence=Q._interpret({"success":True,"email":address("crash"),"result":"valid","safe_to_send":True,"accept_all":False,"disposable":False,"role":False,"reason":"fixture"},address("crash"))
            def settle(aid):
                with pool.transaction() as c:
                    Q._persist_api_result(c,address("crash"),aid,status,reason,evidence,200,{"technical_attempts":0},repository=QEVRepository(c,dialect="postgresql"))
            try:settle(wrong)
            except RuntimeError as exc:assert str(exc)=="QEV paid result claim mismatch";worker_checks+=1
            else:raise AssertionError("Cross-address attempt settled")
            assert row_pg("crash")["status"]=="verifying";worker_checks+=1
            settle(right)
            assert row_pg("crash")["status"]=="passed";worker_checks+=1
            try:settle(right)
            except RuntimeError as exc:assert str(exc)=="QEV paid result claim mismatch";worker_checks+=1
            else:raise AssertionError("Completed attempt settled twice")
            with admin.transaction():
                assert admin.execute("SELECT count(*) FROM p3_prospect.crm_qev_api_evidence WHERE audit_id=%s",(right,)).fetchone()[0]==1;worker_checks+=1
            # Shared-domain cache cannot regress to an older observation.
            with pool.transaction() as c:
                repo=QEVRepository(c,dialect="postgresql")
                repo.query("mx_save","cache-fence.example.invalid","ok",1,later_stamp,"2026-12-02 00:00:00")
                repo.query("mx_save","cache-fence.example.invalid","none",0,STAMP,"2026-12-01 00:00:00")
                assert tuple(repo.query("mx_cache","cache-fence.example.invalid",STAMP).fetchone())==("ok",1);worker_checks+=1
            # Confirmed response survives a rollback after all DB writes.
            original_persist=Q._persist_api_result
            def fail_after_write(*args,**kwargs):
                original_persist(*args,**kwargs)
                raise RuntimeError("fixture receipt transaction rolled back")
            def run_receipt(label,transport):
                return run_isolated(pool,configured_path=folder,limit=1,only_email=address(label),mx_resolver=lambda _:("ok",1),transport=transport)
            with patch.object(Q,"_persist_api_result",fail_after_write):
                try:run_receipt("receipt-crash",transport_for("receipt-crash",True))
                except RuntimeError as exc:assert str(exc)=="fixture receipt transaction rolled back";worker_checks+=1
                else:raise AssertionError("Result rollback swallowed")
            receipt_root=root/"qev_result_receipts"
            with admin.transaction():
                aid=admin.execute("SELECT id FROM p3_prospect.crm_qev_api_audit WHERE email=%s",(address("receipt-crash"),)).fetchone()[0]
                assert admin.execute("SELECT result FROM p3_prospect.crm_qev_api_audit WHERE id=%s",(aid,)).fetchone()[0]=="in_flight";worker_checks+=1
                assert not admin.execute("SELECT 1 FROM p3_prospect.crm_qev_api_evidence WHERE audit_id=%s",(aid,)).fetchone();worker_checks+=1
            path=receipt_root/(str(aid)+".json")
            assert path.is_file() and row_pg("receipt-crash")["status"]=="verifying";worker_checks+=1
            with patch.object(Q,"_now",return_value=later):
                result=run_receipt("receipt-crash",no_paid)
            assert result["api_calls"]==0 and row_pg("receipt-crash")["status"]=="passed" and row_pg("receipt-crash")["checked_at"]==STAMP;worker_checks+=1
            assert not path.exists();worker_checks+=1
            with admin.transaction():
                assert admin.execute("SELECT count(*) FROM p3_prospect.crm_qev_api_audit WHERE email=%s",(address("receipt-crash"),)).fetchone()[0]==1;worker_checks+=1
                assert admin.execute("SELECT completed_at FROM p3_prospect.crm_qev_api_evidence WHERE audit_id=%s",(aid,)).fetchone()[0]==STAMP;worker_checks+=1
            # Commit happened, but receipt deletion failed: next worker
            # verifies immutable result and removes the file without rewriting.
            original_unlink=Path.unlink
            def fail_delete(path,*args,**kwargs):
                if path.parent==receipt_root:raise OSError("fixture lost cleanup")
                return original_unlink(path,*args,**kwargs)
            with patch.object(Path,"unlink",fail_delete):
                try:run_receipt("receipt-commit",transport_for("receipt-commit",True))
                except OSError as exc:assert str(exc)=="fixture lost cleanup";worker_checks+=1
                else:raise AssertionError("Fixture cleanup failure swallowed")
            assert row_pg("receipt-commit")["status"]=="passed" and len(list(receipt_root.glob("*.json")))==1;worker_checks+=1
            result=run_receipt("receipt-commit",no_paid)
            assert result["api_calls"]==0 and not list(receipt_root.glob("*.json"));worker_checks+=1
            # Corrupt receipt is a startup blocker, not a paid retry.
            with patch.object(Q,"_persist_api_result",fail_after_write):
                try:run_receipt("receipt-corrupt",transport_for("receipt-corrupt",True))
                except RuntimeError:worker_checks+=1
                else:raise AssertionError("Fixture rollback failed")
            path=next(receipt_root.glob("*.json"))
            original_bytes=path.read_bytes()
            path.write_text('{"invalid":true}')
            try:run_receipt("receipt-corrupt",no_paid)
            except (KeyError,ValueError):worker_checks+=1
            else:raise AssertionError("Corrupt receipt accepted")
            assert path.exists() and row_pg("receipt-corrupt")["status"]=="verifying";worker_checks+=1
            path.write_bytes(original_bytes)
            assert run_receipt("receipt-corrupt",no_paid)["api_calls"]==0 and row_pg("receipt-corrupt")["status"]=="passed";worker_checks+=1
            # A missing result-write column must fail before DNS/paid I/O.
            with admin.transaction():
                admin.execute("REVOKE UPDATE (last_error) ON p3_prospect.crm_qev_verifications FROM p3_qev_worker")
            try:run_isolated(pool,configured_path=folder,limit=1,only_email=address("denied"),mx_resolver=lambda _:("ok",1),transport=no_paid)
            except PermissionError:worker_checks+=1
            else:raise AssertionError("Incomplete worker permission accepted")
            assert row_pg("denied")["status"]=="queued"
            worker_checks+=1
            with admin.transaction():
                admin.execute("GRANT UPDATE (last_error) ON p3_prospect.crm_qev_verifications TO p3_qev_worker")
            result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("quota"),mx_resolver=lambda _:("ok",1),transport=transport_for("quota",True))
            assert result["api_calls"]==1 and row_pg("quota")["reason"]=="http_429"
            worker_checks+=1
            dns_calls=[]
            result=run_isolated(pool,configured_path=folder,limit=1,only_email=address("denied"),mx_resolver=lambda domain:(dns_calls.append(domain) or ("ok",1)),transport=no_paid)
            assert result["api_calls"]==0 and not dns_calls and row_pg("denied")["status"]=="queued"
            worker_checks+=1
            with admin.transaction():
                assert admin.execute("SELECT count(*) FROM p3_prospect.email_outbox WHERE id LIKE 'WORK-%' AND status='awaiting_approval'").fetchone()[0]==len(worker_labels)
                worker_checks+=1
            print(json.dumps({"qev_worker_entry_checks":worker_checks}),flush=True)
    print(json.dumps({"qev_gate_role_checks":checks,"ordinary_tables":report["ordinary_tables"],
        "production_rows_loaded":0,"real_external_calls":0,"full_worker_ready":False}),flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--schema-source",type=Path,required=True)
    a=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:
        run(admin,root,a.schema_source)


if __name__=="__main__":main()
