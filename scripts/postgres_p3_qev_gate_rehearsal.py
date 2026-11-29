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
            insert("crm_qev_verifications",dict(email=addr(label),status="blocked" if label=="invalid" else "uncertain",verdict="invalid" if label=="invalid" else "valid",safe_to_send=0,accept_all=1,role_email=0,disposable=0,checked_at=STAMP,updated_at=STAMP))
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
                postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=contract,max_size=1) as pool:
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
