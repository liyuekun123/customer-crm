"""Compare real SQLite and PG task facts using identical synthetic fixtures."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import secrets
import sqlite3
from unittest.mock import patch

from postgres_isolated_rehearsal import cluster,PG
from postgres_catalog_shape import verify_shape
from postgres_runtime_pool import RuntimePool
from postgres_task_context import PrivateTaskContext,CONTEXT_TABLES
import task_work_service as TWS
import db

ROLE="p3_task_context_reader"
OLD="2026-09-30 09:00:00"
BASE="2026-09-30 10:00:00"
NEW="2026-09-30 11:00:00"

def fixtures(c,dialect):
    def add(table,**fields):
        marker="%s" if dialect=="pg" else "?"
        c.execute("INSERT INTO "+table+"("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(fields.values()))
    for cid in ("review","reply","empty","foreign"):
        add("customers",id=cid,name="Synthetic "+cid,status="active",created_at=OLD,updated_at=OLD)
    add("contacts",id="contact-review",customer_id="review",name="Synthetic buyer",email="buyer@example.invalid",is_primary=1,verified_at=NEW)
    add("contacts",id="contact-foreign",customer_id="foreign",name="Unrelated synthetic buyer",is_primary=1)
    add("prospect_candidates",id="candidate-review",company_name="Synthetic candidate",crm_customer_id="review",created_at=OLD,updated_at=OLD)
    add("prospect_evidence",id="evidence-review",candidate_id="candidate-review",evidence_type="website",source_url="https://example.invalid",created_at=NEW)
    add("sales_opportunities",id="opp-review",customer_id="review",source_candidate_id="candidate-review",title="Synthetic opportunity",stage="researching",created_at=OLD,updated_at=NEW)
    add("sales_opportunities",id="opp-other",customer_id="review",title="Other synthetic opportunity",stage="researching",created_at=OLD,updated_at=OLD)
    add("events",id="EVT-FIXTURE-OUT",customer_id="reply",channel="email",direction="outbound",message_id="<fixture@example.invalid>",occurred_at_bj=OLD,created_at=OLD)
    add("events",id="EVT-FIXTURE-REPLY",customer_id="reply",channel="email",direction="inbound",event_type="客户回复",occurred_at_bj=NEW,created_at=NEW)
    add("events",id="EVT-FIXTURE-NULL",customer_id="reply",channel="other",direction="outbound")
    add("events",id="EVT-FIXTURE-FOREIGN",customer_id="foreign",channel="email",direction="inbound",event_type="客户回复",occurred_at_bj=NEW,created_at=NEW)
    add("tasks",id="TSK-FIXTURE-SOURCE",customer_id="reply",action="历史已完成任务",status="done",sent_event_id="EVT-FIXTURE-OUT",created_at=OLD,updated_at=OLD)
    add("tasks",id="TSK-FIXTURE-REPLY",customer_id="reply",action="若无回复，准备一次简短跟进",source_task_id="TSK-FIXTURE-SOURCE",source_event_id="EVT-FIXTURE-OUT",created_at=BASE,updated_at=BASE)
    add("tasks",id="TSK-FIXTURE-REVIEW",customer_id="review",action="内部复核是否出现新项目",opportunity_id="opp-review",created_at=BASE,updated_at=BASE)
    add("tasks",id="TSK-FIXTURE-OTHER",customer_id="review",action="内部复核是否出现新项目",opportunity_id="opp-other",created_at=BASE,updated_at=BASE)
    add("tasks",id="TSK-FIXTURE-EMPTY",customer_id="empty",action="若无回复，准备一次简短跟进",created_at=BASE,updated_at=BASE)
    add("tasks",id="TSK-FIXTURE-QUOTE",customer_id="review",action="报价准备",task_type="opportunity_prepare_quote_sample",opportunity_id="opp-review",created_at=BASE,updated_at=BASE)
    add("email_outbox",id="EML-FIXTURE-ANCHOR",customer_id="reply",crm_event_id="EVT-FIXTURE-OUT",to_addr="fixture@example.invalid",status="sent",approval_status="approved",sent_at=OLD,created_at=OLD,updated_at=OLD)
    add("email_inbound",id="IN-FIXTURE",imap_folder="fixture",imap_uidvalidity="1",imap_uid="1",kind="reply",match_status="applied",customer_id="reply",received_at_bj=NEW,created_at=NEW,updated_at=NEW)
    add("email_bounces",id="BOU-FIXTURE",imap_folder="fixture",imap_uidvalidity="1",imap_uid="2",recipient="fixture@example.invalid",customer_id="reply",outbox_id="EML-FIXTURE-ANCHOR",match_status="applied",bounced_at=NEW,created_at=NEW)
    add("whatsapp_outbox",id="WA-FIXTURE",customer_id="reply",recipient_name="Synthetic",phone_e164="+15550100000",message="Fixture",send_at_beijing=OLD,status="sent",approval_status="approved",content_hash="fixture",extension_status="sent",executed_at=OLD)
    add("whatsapp_inbound",id="WAI-FIXTURE",phone_e164="+15550100000",message_key="fixture",customer_id="reply",direction="inbound",match_status="applied",timestamp_text=NEW)
    add("email_reply_analysis",id="ERA-FIXTURE",inbound_id="IN-FIXTURE",customer_id="reply",provider="fixture",prompt_version="v1",input_hash="fixture",status="analyzed",analyzed_at=NEW)
    add("whatsapp_reply_assist",id="WRA-FIXTURE",event_id="EVT-FIXTURE-REPLY",customer_id="reply",provider="fixture",prompt_version="v1",input_hash="fixture",status="analyzed",analyzed_at=NEW)
    add("change_log",entity="customers",entity_id="review",field="notes",actor="web",old_value="",new_value="synthetic change",changed_at=NEW)
    add("change_log",entity="customers",entity_id="foreign",field="notes",actor="web",old_value="",new_value="unrelated synthetic change",changed_at=NEW)

def snapshot(c,tid):
    context=TWS.load_task_context(c,tid)
    classification=TWS.classify_task(context["task"])
    facts=TWS.evaluate_task_facts(context,classification)
    return {"context":context,"classification":classification,"facts":facts,
            "plan":TWS.plan_task_action(context,classification,facts)}

def project(value):
    # The source catalog may contain columns beyond a freshly initialized
    # SQLite schema; compare all decision outputs and evidence identities.
    ctx=value["context"]
    evidence={}
    for key,val in ctx.items():
        if isinstance(val,list):
            evidence[key]=[x.get("id") if isinstance(x,dict) else x for x in val]
        elif isinstance(val,dict) and "id" in val:evidence[key]=val["id"]
        else:evidence[key]=val
    return {**value,"context":evidence}

def run(admin,root,source):
    from psycopg import sql,errors
    report=verify_shape(admin,extended=True,schema="p3_task_claim",keep=True,source_path=source)
    password=secrets.token_urlsafe(32)
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_task_claim,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute(sql.SQL("CREATE ROLE p3_task_context_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(password)))
        admin.execute("GRANT USAGE ON SCHEMA p3_task_claim TO p3_task_context_reader")
        admin.execute(sql.SQL("GRANT SELECT ON {} TO p3_task_context_reader").format(sql.SQL(",").join(map(sql.Identifier,CONTEXT_TABLES))))
        fixtures(admin,"pg")
    checks=0
    with closing(db.get_conn(str(root/"fixture.sqlite"))) as local:
        db.init_db(local)
        fixtures(local,"sqlite")
        local.commit()
        with RuntimePool(root,ROLE,password,max_size=2,timeout=5) as pool:
            reader=PrivateTaskContext(pool)
            with patch.object(TWS,"get_conn",side_effect=AssertionError("Unexpected implicit SQLite connection")):
                results={}
                for tid in ("TSK-FIXTURE-REPLY","TSK-FIXTURE-REVIEW","TSK-FIXTURE-OTHER","TSK-FIXTURE-EMPTY"):
                    actual=reader.evaluate(tid)
                    expected=snapshot(local,tid)
                    assert project(actual)==project(expected),tid
                    results[tid]=actual
                    checks+=1
                reply=results["TSK-FIXTURE-REPLY"]
                assert reply["context"]["anchor_email_outbox"]["id"]=="EML-FIXTURE-ANCHOR";checks+=1
                assert reply["context"]["latest_outbound_event"]["id"]=="EVT-FIXTURE-OUT";checks+=1
                assert reply["facts"]["reply_exists"];checks+=1
                for key,expected_id in (("latest_bounce","BOU-FIXTURE"),("latest_sent_whatsapp","WA-FIXTURE"),
                    ("latest_inbound_whatsapp","WAI-FIXTURE"),("latest_email_ai","ERA-FIXTURE"),("latest_whatsapp_ai","WRA-FIXTURE")):
                    assert reply["context"][key]["id"]==expected_id;checks+=1
                assert reply["facts"]["primary_branch"]=="reply" and reply["facts"]["bounce_exists"];checks+=1
                review=results["TSK-FIXTURE-REVIEW"]
                assert review["facts"]["new_source_evidence_exists"] and review["facts"]["new_user_input_exists"];checks+=1
                assert [x["id"] for x in review["context"]["recent_source_evidence"]]==["evidence-review"];checks+=1
                assert [x["entity_id"] for x in review["context"]["recent_user_changes"]]==["review"];checks+=1
                assert not results["TSK-FIXTURE-OTHER"]["context"]["recent_source_evidence"];checks+=1
                assert results["TSK-FIXTURE-EMPTY"]["facts"]["sent_state_missing"];checks+=1
                try:reader.evaluate("TSK-FIXTURE-QUOTE")
                except NotImplementedError:checks+=1
                else:raise AssertionError("Unsupported quote assessment must not appear complete")
                try:reader.evaluate("missing")
                except KeyError:checks+=1
                else:raise AssertionError("Missing task accepted")
            with pool.transaction(read_only=True) as c:
                assert c.execute("SHOW transaction_read_only").fetchone()[0]=="on";checks+=1
            try:
                with pool.transaction() as c:c.execute("UPDATE tasks SET note='fixture forbidden'")
            except errors.InsufficientPrivilege:checks+=1
            else:raise AssertionError("Context reader has task write access")
    print(json.dumps({"task_context_checks":checks,"mapped_tables":report["ordinary_tables"],
                      "production_rows":0,"external_calls":0}),flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--schema-source",type=Path)
    args=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(args.bin) as root,closing(PG.connect(root)) as admin:
        run(admin,root,args.schema_source)

if __name__=="__main__":main()
