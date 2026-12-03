#!/usr/bin/env python3
"""Actual cached recipient and thread gates against an isolated PG catalogue."""
import argparse, datetime as dt, json, os, secrets, tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from postgres_isolated_rehearsal import cluster,PG
from postgres_catalog_shape import verify_shape
from postgres_p3_approval_rehearsal import authenticate
from postgres_runtime_pool import RuntimePool
from approval_evidence_repository import EvidenceRepository,TABLES
import postgres_p3_approval_schema as APPROVAL_SCHEMA
import postgres_p3_approval_authorization as AUTH_SCHEMA
import postgres_p3_approval_replay as REPLAY_SCHEMA
import postgres_p3_approval_lifecycle as LIFECYCLE
import postgres_p3_approval_write_scope as WRITE_SCOPE
import postgres_p3_approval_receipt_scope as RECEIPT_SCOPE
import postgres_p3_approval_session_scope as SESSION_SCOPE
from postgres_approval_transaction import approve,change_review_hold,Store
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_mailbox as MAIL
import multi_sales_attachment_receipt_m643 as FILES
import email_engagement_service as ENG
from fastapi import HTTPException
from concurrent.futures import ThreadPoolExecutor
import threading
import db
import quickemailverification_service as Q
import qev_delivery_policy as D
import temporary_delivery_policy as T
import multi_sales_original_approval_m634 as A
import multi_sales_sent_parent_proof as P
import email_reply_builder as R
import email_local_hours_policy as HOURS
import lanjing_web_form_reply_evidence as WEB
import lanjing_held_review_policy as HELD
import lanjing_generic_recipient_review as GENERIC
import customer_intake as INTAKE
import lanjing_intake_trial_service as TRIAL
import email_outbox_service as EOS
import lanjing_development_followup_service as CAD
import sales_recipient_policy as SALES
import lanjing_initial_outreach_service as FIRST
import manual_owner_intake_exclusion as SOFT
import email_country_policy_exception as COUNTRY
import customer_knowledge_service as KNOWLEDGE
import customer_knowledge_projection as KNOWLEDGE_SCHEMA
import ai_reply_clarification_service as CLAR
import commercial_request_coverage_service as COVER
import luoke_business_context as BRAND
import sqlite3
from functools import partial
from types import SimpleNamespace

ROLE="p3_evidence_reader"
SCHEMA="p3_evidence"
STAMP="2026-11-28 06:00:00"
AT="2026-11-27 09:00:00"
MID="<fixture.sent@example.invalid>"
LEGACY_MID="<fixture.legacy@lanjingchemical.com>"
TEXT="We supply fictional laboratory material for synthetic customer trials."
BASE={"customer_id":"ca","contact_id":"con-history","to_addr":"history@example.invalid"}
PARENT=dict(id="sent-parent",customer_id="ca",contact_id="con-history",to_addr=BASE["to_addr"],
 subject="Synthetic trial",body_text=TEXT,status="sent",smtp_status="sent",
 delivery_status="smtp_accepted_all",archive_status="archived",email_mcp_msgid="job-fixture",
 sent_at=AT,smtp_message_id=MID,references_json="[]",sales_owner_user_id="usr_fixture_a",mailbox_account_id="mail-fixture-a")
INBOUND=dict(id="in-fixture",customer_id="ca",mailbox_account_id="mail-fixture-a",
 imap_folder="INBOX",imap_uid="1",kind="reply",match_status="applied",
 from_addr="reply@example.invalid",from_name="Buyer Fixture",subject="Test inquiry",
 message_id="<fixture.in@example.invalid>",received_at_bj=AT,body_text="Please send synthetic data.",
 references_json='["<previous@example.invalid>"]')

def add(c,table,row,pg):
    c.execute("INSERT INTO "+table+"("+",".join(row)+") VALUES("+",".join(["%s" if pg else "?"]*len(row))+")",tuple(row.values()))

def fixtures(c,pg):
    for uid,username,role in (("usr_fixture_a","a@example.invalid","sales"),("usr_fixture_b","b@example.invalid","sales"),("usr_alex","alexli","admin")):
        if not pg and c.execute("SELECT 1 FROM crm_users WHERE id=?",(uid,)).fetchone():
            c.execute("UPDATE crm_users SET username=?,display_name='Fixture',role=?,status='active' WHERE id=?",(username,role,uid))
        else:
            add(c,"crm_users",dict(id=uid,username=username,display_name="Fixture",role=role,status="active"),pg)
    for aid,addr in (("mail-fixture-a","a@example.invalid"),("mail-fixture-b","b@example.invalid"),("mail_alex_lanjing","alex@lanjingchemical.com")):
        if not pg and c.execute("SELECT 1 FROM channel_accounts WHERE id=?",(aid,)).fetchone():
            c.execute("UPDATE channel_accounts SET verification_status='verified',enabled=1 WHERE id=?",(aid,))
        else:
            add(c,"channel_accounts",dict(id=aid,company_id="LANJING",channel="email",address_normalized=addr,verification_status="verified",enabled=1),pg)
    for cid,country,tz in (("ca","韩国","Asia/Seoul"),("cb",None,None),("us","美国","America/New_York"),("form",None,None),("replace",None,None)):
        add(c,"customers",dict(id=cid,name="Fixture "+cid,owner_user_id="usr_fixture_a",country=country,tz=tz),pg)
    if not pg:
        c.execute("""CREATE TABLE IF NOT EXISTS email_engagement_manifests(
            email_id TEXT PRIMARY KEY,rendered_hash TEXT,enabled INTEGER,revoked_at_utc TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS email_engagement_tokens(
            token_hash TEXT PRIMARY KEY,email_id TEXT,kind TEXT,revoked_at_utc TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS lanjing_company_configuration(
            company_id TEXT PRIMARY KEY,legal_name TEXT,display_name TEXT,sender_email TEXT,
            signature_brand TEXT,old_history_company TEXT,operational_status TEXT,created_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS lanjing_history_links(
            lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT,shared_identity_id TEXT,
            verified_at TEXT,verified_by TEXT,linked_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS lanjing_country_release_audit(
            customer_id TEXT PRIMARY KEY,release_policy TEXT)""")
    add(c,"lanjing_company_configuration",dict(company_id="LANJING",legal_name="Fixture",display_name="Fixture",
        sender_email="alex@lanjingchemical.com",signature_brand="lanjing",old_history_company="LUOKE",
        operational_status="ready_for_manual_approval",created_at=AT),pg)
    add(c,"lanjing_history_links",dict(lanjing_customer_id="ca",legacy_customer_id="CUS-90001",
        shared_identity_id="KID:CUS-90001",verified_at=AT,verified_by="fixture",linked_at=AT),pg)
    if not pg:c.execute("DELETE FROM products")
    add(c,"products",dict(code="AO-1010",name="Fixture AO-1010",category="AO",cas="6683-19-8",
        applications="Fixture",aliases="1010",source="fixture"),pg)
    # Independent fixture customers for actual cadence stages. A historical
    # duplicate Message-ID (different case) and a scheduled row must not
    # count as a real send. Keep other evidence scenarios unchanged.
    for n in (1,2,3,4):
        cid="cad"+str(n)
        add(c,"customers",dict(id=cid,name="Fixture cadence "+str(n),owner_user_id="usr_fixture_a",country="韩国",tz="Asia/Seoul"),pg)
        contact="con-"+cid
        address=cid+"@example.invalid"
        add(c,"contacts",dict(id=contact,customer_id=cid,name="Fixture",email=address),pg)
        for i in range(1,n+1):
            add(c,"email_outbox",{**PARENT,"id":cid+"-sent"+str(i),
                "customer_id":cid,"contact_id":contact,"to_addr":address,
                "email_mcp_msgid":cid+"-job"+str(i),
                "smtp_message_id":"<"+cid+"-"+str(i)+"@example.invalid>",
                "sent_at":("2026-11-27 09:00:00","2026-12-04 08:00:00","2026-12-14 08:00:00","2026-12-28 08:00:00")[i-1],
                "status":"sent_archive_failed" if i==2 else "sent"},pg)
        if n==1:
            add(c,"email_outbox",{**PARENT,"id":cid+"-zzduplicate","customer_id":cid,"contact_id":contact,"to_addr":address,
                "email_mcp_msgid":cid+"-duplicate-job","smtp_message_id":"<CAD1-1@EXAMPLE.INVALID>",
                "sent_at":"2026-11-28 09:00:00"},pg)
            add(c,"email_outbox",{**PARENT,"id":cid+"-queued","customer_id":cid,"contact_id":contact,"to_addr":address,
                "email_mcp_msgid":cid+"-queued-job","smtp_message_id":"<queued@example.invalid>",
                "sent_at":None,"status":"scheduled"},pg)
        for stage in (2,3,4):
            add(c,"tasks",dict(id=cid+"-stage"+str(stage),customer_id=cid,action="Synthetic cadence",
                task_type=CAD.TYPE,status="open",note="[first_touch="+cid+"-sent1;step="+str(stage)+"]"),pg)
    for tid,kind,note in (("purpose-quote","opportunity_follow_quote_sample","Fixture"),
        ("purpose-manual",CAD.TYPE,"Manual note"),("purpose-bad-parent",CAD.TYPE,"[first_touch=wrong;step=2]")):
        add(c,"tasks",dict(id=tid,customer_id="cad1",action="Synthetic purpose",task_type=kind,status="open",note=note),pg)
    for name in ("good","bad","uncertain","risk","unproven","card","history","reply","later","cool","oldcool"):
        row=dict(id="con-"+name,customer_id="ca",name="Fixture "+name,email=name+"@example.invalid",verify_result="通过",email_mx=1,verified_at=AT,is_do_not_send=0)
        if name=="good":row.update(source="Fixture verified website")
        if name=="risk":
            row.update(source="Agent官网研究: fixture",notes="页面摘录：risk@example.invalid")
        if name=="card":
            row.update(source="Customer Intake business card: fixture")
        add(c,"contacts",row,pg)
    for name,verdict,safe,accept,disposable in (("good","valid",1,0,0),("bad","invalid",0,0,0),("uncertain","unknown",0,0,0),("risk","valid",0,1,0),("unproven","valid",0,1,0),("card","valid",0,1,0),("cool","valid",1,0,0),("oldcool","valid",1,0,0)):
        add(c,"crm_qev_verifications",dict(email=name+"@example.invalid",status="passed" if verdict=="valid" else "blocked",verdict=verdict,safe_to_send=safe,accept_all=accept,role_email=0,disposable=disposable,checked_at=AT,updated_at=AT),pg)
    for addr,verdict in (("MiXeD-Evidence@Example.Invalid","invalid"),("Ä-evidence@example.invalid","invalid"),("ä-evidence@example.invalid","valid")):
        add(c,"crm_qev_verifications",dict(email=addr,status="blocked" if verdict=="invalid" else "passed",verdict=verdict,safe_to_send=int(verdict=="valid"),accept_all=0,role_email=0,disposable=0,checked_at=AT,updated_at=AT),pg)
    # Synthetic card provenance, including a stale/forged ledger receipt.
    add(c,"crm_customer_intake",dict(id="card-source",owner_user_id="usr_fixture_a",
        source="business_card",request_key="fixture-card-source",customer_id="ca",
        status="created_hold",notes="历史展会名片\n候选联系人：姓名：Fixture Card；邮箱：namedcard@example.invalid；岗位：Buyer",
        created_at=AT,updated_at=AT),pg)
    for label,kind,valid in (
        ("namedcard","intake",True),("cardwrongname","intake",False),
        ("ledgergood","ledger",True),("ledgerwrongowner","ledger",False),
        ("ledgerwrongemail","ledger",False),("ledgerwrongkey","ledger",False),
        ("ledgerunresolved","ledger",False),("ledgerbadjson","ledger",False),
        ("ledgermissing","ledger",False),("ledgerblocked","ledger",False),
        ("ledgerinvalid","ledger",False)):
        addr=label+"@example.invalid"
        name="Fixture Card" if label=="namedcard" else "Fixture "+label
        source=(TRIAL.CARD_SOURCE_PREFIX+"card-source" if kind=="intake"
                else TRIAL.LEDGER_CARD_PREFIX+"fixture-"+label)
        contact=dict(id="con-"+label,customer_id="ca",name=name,email=addr,
            verify_result="通过",email_mx=1,verified_at=AT,is_do_not_send=int(label=="ledgerblocked"),source=source)
        add(c,"contacts",contact,pg)
        verdict="invalid" if label=="ledgerinvalid" else "valid"
        add(c,"crm_qev_verifications",dict(email=addr,status="passed" if verdict=="valid" else "blocked",
            verdict=verdict,safe_to_send=0,accept_all=0,role_email=1,disposable=0,checked_at=AT,updated_at=AT),pg)
        if kind=="ledger" and label!="ledgermissing":
            proof=dict(customer_id="cb" if label=="ledgerwrongowner" else "ca",
                contact_id=contact["id"],email="wrong@example.invalid" if label=="ledgerwrongemail" else addr,
                name=name,source_key="wrong" if label=="ledgerwrongkey" else "fixture-"+label,
                identity_resolved=label!="ledgerunresolved")
            add(c,"change_log",dict(entity="contacts",entity_id=contact["id"],field="source",
                actor=TRIAL.LEDGER_CARD_ACTOR,reason=TRIAL.LEDGER_CARD_REASON,new_value=source,
                changed_at=AT,evidence_json="[]" if label=="ledgerbadjson" else json.dumps(proof)),pg)
    add(c,"crm_qev_api_audit",dict(email="good@example.invalid",requested_at=AT,result="passed"),pg)
    add(c,"email_outbox",PARENT,pg)
    add(c,"email_outbox",{**PARENT,"id":"sent-legacy","email_mcp_msgid":"job-legacy-fixture","sent_at":"2026-11-26 09:00:00","smtp_message_id":LEGACY_MID,"mailbox_account_id":None,"sales_owner_user_id":"usr_alex"},pg)
    add(c,"email_outbox",{**PARENT,"id":"sent-later","email_mcp_msgid":"job-later-fixture","to_addr":"later@example.invalid","contact_id":"con-later","smtp_message_id":"<later@example.invalid>"},pg)
    add(c,"email_inbound",INBOUND,pg)
    add(c,"ai_reply_clarifications",dict(id="clar-fixture",inbound_id=INBOUND["id"],customer_id="ca",
       round=1,source_hash="fixture",questions_json="[]",answers_json="[]",state="pending",created_at=AT,updated_at=AT),pg)
    add(c,"email_reply_analysis",dict(id="analysis-fixture",inbound_id=INBOUND["id"],customer_id="ca",
       provider="fixture",prompt_version="fixture",input_hash="fixture",status="analyzed",requested_products_json='["AO-1010"]'),pg)

    add(c,"contacts",dict(id="con-sales",customer_id="ca",name="Fixture Sales",email="sales@example.invalid",source="Fixture"),pg)
    add(c,"email_inbound",{**INBOUND,"id":"in-sales","imap_uid":"55","contact_id":"con-sales",
        "from_addr":"sales@example.invalid","message_id":"<sales-fixture@example.invalid>",
        "cc_json":json.dumps(["buyer@example.invalid"])},pg)
    for cid,fields in (
        ("soft",dict(excluded=1,source_primary="Customer Intake",exclude_reason=SOFT.SOFT_INTAKE_REASON,
          lifecycle_source="customer-lifecycle-v1",lifecycle_state="do_not_contact")),
        ("country",dict(country="中国",excluded=1,exclude_reason=COUNTRY.EXCLUDED_COUNTRY_REASON)),
        ("hard",dict(country="中国",excluded=1,exclude_reason="Explicit refusal"))):
        add(c,"customers",dict(id=cid,name="Fixture "+cid,owner_user_id="usr_fixture_a",**fields),pg)
    add(c,"change_log",dict(entity="email_outbox",entity_id="soft-draft",field="created",
        actor="web",new_value="awaiting_approval",changed_at=STAMP),pg)

    add(c,"email_bounces",dict(id="bounce-fixture",recipient="later@example.invalid",imap_folder="INBOX",imap_uid="2",match_status="applied",bounced_at="2026-11-27 10:00:00"),pg)
    for name,at,uid in (("cool",AT,"3"),("oldcool","2026-11-10 09:00:00","4")):
        add(c,"email_temporary_delivery_failures",dict(id="temp-"+name,recipient=name+"@example.invalid",status_code="4.2.2",occurred_at=at,imap_folder="INBOX",imap_uid=uid,created_at=at),pg)

    # First-party form origin proof and actual held review provenance.
    add(c,"contacts",dict(id="form-contact",customer_id="form",name="Fixture",email="form@example.invalid",is_do_not_send=0,verify_result="待核验"),pg)
    add(c,"events",dict(id="form-event",customer_id="form",contact_id="form-contact",direction="in",channel="web_form",event_type="询价",source="lanjingchemical.com website form",message_id="website:fixture"),pg)
    add(c,"tasks",dict(id="form-task",customer_id="form",action="Fixture reply",task_type="reply_review",trigger_type="website_inquiry",source_event_id="form-event",status="open",is_send=0),pg)
    for cid,eid,addr,actor,reason in (
      ("ca","hold-manual","good@example.invalid","usr_fixture_a","本人挂起待审；不批准"),
      ("ca","hold-invalid","bad@example.invalid","usr_fixture_a","本人挂起待审"),
      ("ca","hold-qev","good@example.invalid","qev_delivery_policy","QEV 确认无效邮箱"),
      ("ca","hold-info","info@example.invalid","lanjing_generic_review_worker","低优先级通用邮箱稿进入限时联系人复查"),
      ("ca","hold-sales","sales@example.invalid","lanjing_generic_review_worker","低优先级通用邮箱稿进入限时联系人复查"),
      ("ca","hold-restricted","good@example.invalid","usr_fixture_a","本人挂起待审"),
      ("replace","hold-replace","good@example.invalid","usr_fixture_a","本人挂起待审"),
      ("ca","hold-noaudit","good@example.invalid",None,None)):
        add(c,"email_outbox",dict(id=eid,customer_id=cid,to_addr=addr,status="awaiting_approval",approval_status="awaiting_approval",review_held_at=STAMP),pg)
        if actor:add(c,"change_log",dict(entity="email_outbox",entity_id=eid,field="review_held_at",actor=actor,reason=reason,new_value=STAMP,changed_at=STAMP),pg)
        if eid in ("hold-info","hold-sales","hold-restricted"):
            add(c,"lanjing_generic_draft_reviews",dict(email_id=eid,customer_id=cid,started_at=STAMP,deadline_date="2026-12-02",held_at=STAMP,
                state="waiting_qualified_contact" if eid=="hold-restricted" else "research",reason="sales_referral_prohibited" if eid=="hold-restricted" else "bounded_contact_research",updated_at=STAMP),pg)
    add(c,"crm_intake_trial_jobs",dict(customer_id="replace",stage="named_priority_redraft",next_attempt_at=STAMP,outbox_id="hold-replace",updated_at=STAMP),pg)
    add(c,"change_log",dict(entity="email_outbox",entity_id="form-draft",field="created",actor="web",new_value="awaiting_approval",changed_at=STAMP),pg)


def setup(admin,source_path=None):
    from psycopg import sql
    report=verify_shape(admin,extended=True,schema=SCHEMA,keep=True,source_path=source_path)
    pw=secrets.token_urlsafe(32)
    writer_pw=secrets.token_urlsafe(32)
    authorizer_pw=secrets.token_urlsafe(32)
    identity_pw=secrets.token_urlsafe(32)
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_evidence,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute("SET LOCAL password_encryption='scram-sha-256'")
        admin.execute(sql.SQL("CREATE ROLE p3_evidence_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(pw)))
        admin.execute(sql.SQL("CREATE ROLE p3_approval_writer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(writer_pw)))
        admin.execute(sql.SQL("CREATE ROLE p3_approval_authorizer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(authorizer_pw)))
        admin.execute(sql.SQL("CREATE ROLE p3_session_authorizer LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(authorizer_pw)))
        admin.execute(sql.SQL("CREATE ROLE p3_identity_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(identity_pw)))
        admin.execute("GRANT USAGE ON SCHEMA p3_evidence TO p3_identity_reader")
        admin.execute("GRANT SELECT(id,username,display_name,role,status,session_version) ON crm_users TO p3_identity_reader")
        admin.execute("GRANT SELECT(user_id,account_id,active,permission) ON user_channel_bindings TO p3_identity_reader")
        admin.execute("GRANT SELECT(id,address_normalized,company_id,channel) ON channel_accounts TO p3_identity_reader")
        admin.execute("CREATE ROLE p3_approval_guard NOLOGIN NOSUPERUSER NOBYPASSRLS")
        fixtures(admin,True)
        assert APPROVAL_SCHEMA.install(admin)
        admin.execute("GRANT USAGE ON SCHEMA p3_evidence TO p3_evidence_reader,p3_approval_writer,p3_approval_guard")
        # Trusted internal-only cross-mailbox read scope. No account credentials,
        # audit history mutation, outbox mutation or sending privileges.
        admin.execute("GRANT SELECT ON crm_qev_verifications,email_outbox,email_inbound,contacts,email_bounces,email_temporary_delivery_failures TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id) ON crm_qev_api_audit TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT ON customers TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(code,name,cas,category,applications,aliases,source) ON products TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT ON ai_reply_clarifications TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(inbound_id,requested_products_json) ON email_reply_analysis TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(company_id,sender_email) ON lanjing_company_configuration TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(lanjing_customer_id,legacy_customer_id) ON lanjing_history_links TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(customer_id,release_policy) ON lanjing_country_release_audit TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(customer_id,sent_event_id,extension_status,status) ON whatsapp_outbox TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id,customer_id,task_type,trigger_type,source_event_id,note) ON tasks TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id,customer_id,contact_id,direction,channel,source,message_id) ON events TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id,entity,entity_id,field,actor,reason,old_value,new_value,changed_at,evidence_json) ON change_log TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id,customer_id,source,status,created_at,notes) ON crm_customer_intake TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(outbox_id,stage) ON crm_intake_trial_jobs TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(email_id,state,reason) ON lanjing_generic_draft_reviews TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id,address_normalized,company_id,channel,verification_status,enabled) ON channel_accounts TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT ON email_engagement_manifests,email_engagement_tokens TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(attachments) ON events TO p3_evidence_reader,p3_approval_writer")
        admin.execute("GRANT SELECT(id,username,role,status,display_name) ON crm_users TO p3_approval_writer")
        admin.execute("GRANT SELECT ON channel_accounts,user_channel_bindings,crm_user_preferences,email_account_signatures TO p3_approval_writer")
        admin.execute("GRANT SELECT(mailbox_account_id,transport_key,status) ON mailbox_transport_profiles TO p3_approval_writer")
        admin.execute("GRANT SELECT(email_id) ON personal_email_handoff_intents,personal_email_immediate_intents TO p3_approval_writer")
        admin.execute("GRANT SELECT,INSERT,DELETE ON personal_email_attachment_receipts TO p3_approval_writer")
        admin.execute("GRANT SELECT,INSERT ON personal_email_attachment_receipt_history TO p3_approval_writer")
        admin.execute("GRANT UPDATE(status,approval_status,approved_at,approved_by_user_id,approved_by,approved_content_hash,updated_at,review_held_at,sender_identity_hash,signature_snapshot_hash,content_hash) ON email_outbox TO p3_approval_writer")
        admin.execute("GRANT SELECT(held_at),UPDATE(state,reason,updated_at) ON lanjing_generic_draft_reviews TO p3_approval_writer")
        admin.execute("GRANT INSERT(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) ON change_log TO p3_approval_writer")
        for table in ("change_log","personal_email_attachment_receipt_history"):
            seq=admin.execute("SELECT pg_get_serial_sequence(%s,'id')",(SCHEMA+"."+table,)).fetchone()[0]
            if seq:admin.execute("GRANT USAGE ON SEQUENCE "+seq+" TO p3_approval_writer")
        admin.execute("GRANT SELECT(signature_text,signature_html,show_logo,company_id) ON email_signature_settings TO p3_approval_writer")
        admin.execute("GRANT INSERT(account_id,signature_text,signature_html,show_logo,version,updated_by_user_id,updated_at) ON email_account_signatures TO p3_approval_writer")
        admin.execute("GRANT UPDATE(rendered_hash) ON email_engagement_manifests TO p3_approval_writer")
        assert not APPROVAL_SCHEMA.install(admin)
    return report,pw,writer_pw,authorizer_pw,identity_pw

def schema_checks(admin):
    from psycopg import sql
    from unittest.mock import patch
    class Undo(Exception):pass
    checks=0
    with admin.transaction():
        assert not APPROVAL_SCHEMA.install(admin)
    checks+=1
    for statement in (
        "UPDATE approval_schema_versions SET source_sha256='tampered'",
        "ALTER TABLE personal_email_immediate_intents ADD COLUMN unreviewed text",
        "ALTER TABLE email_outbox DISABLE TRIGGER approval_evidence_fence",
        "DROP TRIGGER approval_evidence_fence ON contacts",
        "DELETE FROM approval_runtime",
        "GRANT EXECUTE ON FUNCTION lock_approval_evidence() TO PUBLIC",
        "ALTER FUNCTION serialize_approval_evidence() SECURITY INVOKER",
        "GRANT SELECT(remote_msgid) ON personal_email_immediate_intents TO PUBLIC"):
        try:
            with admin.transaction():
                APPROVAL_SCHEMA.require_private_admin(admin)
                admin.execute(statement)
                try:APPROVAL_SCHEMA.install(admin)
                except RuntimeError:pass
                else:raise AssertionError("Unreviewed schema accepted")
                raise Undo()
        except Undo:checks+=1
        with admin.transaction():
            assert not APPROVAL_SCHEMA.install(admin)
    with admin.transaction():
        with patch.object(APPROVAL_SCHEMA,"PIN","invalid"):
            try:APPROVAL_SCHEMA.install(admin)
            except RuntimeError:checks+=1
            else:raise AssertionError("Changed source accepted")
    # A rolled-back fresh installation on a private synthetic schema cannot
    # leave a ledger or a partially created fence. Drop only our own new
    # migration objects inside a transaction and use a savepoint for rehearsal.
    try:
        with admin.transaction():
            APPROVAL_SCHEMA.require_private_admin(admin)
            for table in APPROVAL_SCHEMA.GUARDED:
                admin.execute(sql.SQL("DROP TRIGGER approval_evidence_fence ON {}").format(sql.Identifier(table)))
            admin.execute("DROP FUNCTION serialize_approval_evidence()")
            admin.execute("DROP FUNCTION lock_approval_evidence()")
            admin.execute("DROP TABLE approval_schema_versions,approval_runtime,personal_email_immediate_intents")
            real=APPROVAL_SCHEMA.definer
            def fault(*args,**kwargs):
                real(*args,**kwargs)
                raise RuntimeError("Synthetic migration failure")
            try:
                with admin.transaction():
                    with patch.object(APPROVAL_SCHEMA,"definer",side_effect=fault):
                        APPROVAL_SCHEMA.install(admin)
            except RuntimeError as exc:
                assert str(exc)=="Synthetic migration failure"
            else:raise AssertionError("Migration failure not injected")
            assert not any(APPROVAL_SCHEMA.exists(admin,x) for x in (
                "approval_schema_versions","approval_runtime","personal_email_immediate_intents"))
            assert APPROVAL_SCHEMA.install(admin)
            assert not APPROVAL_SCHEMA.install(admin)
            raise Undo()
    except Undo:checks+=2
    with admin.transaction():
        assert not APPROVAL_SCHEMA.install(admin)
    print(json.dumps({"approval_schema_checks":checks}),flush=True)


def outbound(mid=MID,**kw):
    return {**BASE,"id":"draft-fixture","in_reply_to":mid,"references_json":json.dumps([mid]),
       "sales_owner_user_id":"usr_fixture_a","mailbox_account_id":"mail-fixture-a","subject":"Re: Synthetic trial",
       "body_text":"Follow up\n------------------ Original Message ------------------\nSubject: Synthetic trial\nTo: "+BASE["to_addr"]+"\n"+TEXT,
       "body_html":"<blockquote>"+TEXT+"</blockquote>","created_at":STAMP,**kw}
def inbound(**kw):
    mid,refs=R.reply_thread_fields(INBOUND)
    return dict(customer_id="ca",mailbox_account_id="mail-fixture-a",reply_to_inbound_id=INBOUND["id"],in_reply_to=mid,
        references_json=json.dumps(refs),body_text=R.build_reply_body("Fixture reply",INBOUND),
        body_html=R.build_reply_html("Fixture reply",INBOUND),**kw)

def make_archive(path):
    with closing(sqlite3.connect(path)) as c:
        c.executescript(KNOWLEDGE_SCHEMA.SCHEMA)
        add(c,"customer_identity",dict(identity_id="KID:CUS-90001",legacy_customer_id="CUS-90001",
            name="Fixture ca",normalized_name="fixtureca",domain="fixture.example.invalid",legacy_status="待开发"),False)
        add(c,"contact_restrictions",dict(restriction_id="fixture-hard",customer_identity_id="KID:CUS-90001",
            channel="email",address="sales@example.invalid",category="explicit",severity="hard_block",
            evidence_ref="fixture archive evidence"),False)
        c.commit()
    return SimpleNamespace(search_companies=partial(KNOWLEDGE.search_companies,database=path),
        history=partial(KNOWLEDGE.history,database=path))

def run(s,pool,admin,archive):
    counts=dict(qev=0,thread=0,hours=0,form=0,resume=0,card=0,purpose=0,recipient=0,full_initial=0,commercial=0,negative=0)
    with pool.transaction(read_only=True) as p:
        store=EvidenceRepository(p,dialect="postgresql")
        from postgres_worker_preflight import missing_prerequisites
        missing=missing_prerequisites(p,"qev")
        assert ("crm_qev_verifications","SELECT",None) not in missing
        assert ("crm_qev_api_audit","SELECT","id") not in missing
        assert ("crm_qev_api_audit","SELECT","result") in missing
        assert ("crm_qev_verifications","UPDATE","status") in missing
        assert ("crm_intake_trial_jobs","SELECT","contact_id") in missing
        print(json.dumps({"qev_worker_missing_prerequisites":missing}),flush=True)
        for addr,verdict in (("mixed-evidence@example.invalid","invalid"),("MIXED-EVIDENCE@EXAMPLE.INVALID","invalid"),("Ä-EVIDENCE@EXAMPLE.INVALID","invalid"),("ä-EVIDENCE@EXAMPLE.INVALID","valid")):
            assert dict(store.qev(addr))==dict(EvidenceRepository(s).qev(addr))
            assert store.qev(addr)["verdict"]==verdict
            counts["qev"]+=1
        assert Q.explicitly_invalid(s,"mixed-evidence@example.invalid")==Q.explicitly_invalid(p,"mixed-evidence@example.invalid",repository=store)==True
        counts["qev"]+=1
        sale=dict(customer_id="ca",contact_id="con-sales",to_addr="sales@example.invalid",
            reply_to_inbound_id="in-sales",in_reply_to="<sales-fixture@example.invalid>",
            mailbox_account_id="mail-fixture-a",cc="buyer@example.invalid")
        for row,allowed in ((sale,True),({**sale,"reply_to_inbound_id":None},False),
            ({**sale,"mailbox_account_id":"mail-fixture-b"},False),({**sale,"customer_id":"cb"},False),
            ({**sale,"contact_id":"con-good"},False),({**sale,"in_reply_to":"<other@example.invalid>"},False),
            ({**sale,"cc":"sales2@example.invalid, export@example.invalid"},False),
            ({**sale,"to_addr":"buyer@example.invalid","cc":"sales@example.invalid"},True)):
            sq=SALES.errors(s,row);pg=SALES.errors(p,row,repository=store)
            assert sq==pg and (not pg)==allowed,(row,sq,pg)
            counts["recipient"]+=1
        for row,expected in ((sale,"sales@example.invalid"),
            ({**sale,"ai_metadata_json":json.dumps({"source_inbound_id":"in-sales"})},"sales@example.invalid"),
            ({**sale,"ai_metadata_json":json.dumps({"source_inbound_id":"missing"})},None),
            ({**sale,"in_reply_to":"<wrong@example.invalid>"},None),
            ({**sale,"customer_id":"cb"},None),({**sale,"contact_id":"con-good"},None)):
            sq=FIRST._inbound_reply_address(s,row)
            pg=FIRST._inbound_reply_address(p,row,repository=store)
            assert sq==pg==expected
            assert FIRST._verified_inbound_reply_thread(s,row)==FIRST._verified_inbound_reply_thread(p,row,repository=store)
            assert FIRST._original_reply_cc_addresses(s,row,sq)==FIRST._original_reply_cc_addresses(p,row,pg,repository=store)
            counts["recipient"]+=3
        assert FIRST._original_reply_cc_addresses(p,sale,"sales@example.invalid",repository=store)=={"buyer@example.invalid"}
        for cid,eligible in (("ca",False),("country",True),("hard",False)):
            sq=dict(EvidenceRepository(s).customer_policy(cid));pg=dict(store.customer_policy(cid))
            assert sq==pg and COUNTRY.eligibility(pg)==eligible
            errors1=FIRST._restriction_errors(sq,{"restrictions":[]},country_exception=COUNTRY.eligibility(sq))
            errors2=FIRST._restriction_errors(pg,{"restrictions":[]},country_exception=COUNTRY.eligibility(pg))
            assert errors1==errors2 and (not errors2)==(cid!="hard")
            # Explicit archived hard restriction survives commercial exception.
            hard={"restrictions":[{"severity":"hard_block","channel":"all","evidence_ref":"fixture"}]}
            assert FIRST._restriction_errors(pg,hard,country_exception=eligible)
            counts["recipient"]+=3
        draft=dict(id="soft-draft",customer_id="soft",sales_owner_user_id="usr_fixture_a",
          created_at=STAMP,to_addr="buyer@example.invalid",ai_metadata_json=json.dumps({
            "manual_recipient_authorization":{"source":"crm_user_editor","addresses":["buyer@example.invalid"]}}))
        sc=dict(EvidenceRepository(s).customer_policy("soft"));pc=dict(store.customer_policy("soft"))
        assert sc==pc
        for row,allowed in ((draft,True),({**draft,"id":"fake"},False),
            ({**draft,"sales_owner_user_id":"usr_fixture_b"},False),({**draft,"cc":"new@example.invalid"},False),
            ({**draft,"ai_provider":"codex"},False),({**draft,"customer_id":"ca"},False)):
            assert SOFT.permitted(s,row,sc)==SOFT.permitted(p,row,pc,repository=store)==allowed
            counts["recipient"]+=1
        for key,value in (("stop_reason","explicit refusal"),("exclude_reason","hard stop"),
            ("lifecycle_source","manual-stop"),("status","不再开发")):
            assert not SOFT.permitted(p,draft,{**pc,key:value},repository=store)
            counts["recipient"]+=1
        with patch.object(BRAND,"PUBLIC_BRAND","lanjing"):
            assert BRAND.allowed_products(s)==BRAND.allowed_products(p,repository=store)
            counts["commercial"]+=1
            for grade,allowed in (("AO-1010",True),("UV-99999",False)):
                row=dict(ai_provider="http",ai_metadata_json='{"trial_inquiry_only":true}',subject="Fixture "+grade,body_text="We supply "+grade)
                x=EOS.mandatory_ai_source_errors(row,s)
                y=EOS.mandatory_ai_source_errors(row,p,repository=store)
                assert x==y and (not y)==allowed,(grade,x,y)
                counts["commercial"]+=1
            for row,allowed in (({"reply_to_inbound_id":INBOUND["id"]},False),
                ({"reply_to_inbound_id":"missing"},True),({},True)):
                x=CLAR.approval_errors(s,row);y=CLAR.approval_errors(p,row,repository=store)
                assert x==y and (not y)==allowed
                counts["commercial"]+=1
            for row in (
                {"reply_to_inbound_id":INBOUND["id"],"ai_metadata_json":'{'},
                {"reply_to_inbound_id":INBOUND["id"],"ai_metadata_json":'{"quote_preparation_policy":"lanjing-editable-quote-v3","commercial_blocking":true}'},
                {"reply_to_inbound_id":"missing","ai_metadata_json":'{"quote_preparation_policy":"lanjing-editable-quote-v3"}'},
                {"reply_to_inbound_id":INBOUND["id"],"ai_metadata_json":'{"quote_preparation_policy":"lanjing-editable-quote-v3"}',"body_text":"Fixture reply"},
                {"body_text":"Fixture ordinary reply"}):
                assert COVER.approval_errors(s,row)==COVER.approval_errors(p,row,repository=store)
                counts["commercial"]+=1
            good=dict(customer_id="ca",contact_id="con-good",to_addr="good@example.invalid",subject="Fixture supply",body_text="We supply AO-1010.")
            for row,allowed in ((good,True),({**good,"to_addr":"bad@example.invalid"},False),
                ({**good,"to_addr":"sales@example.invalid"},False),
                ({**good,"cc":"sales@example.invalid"},False),
                ({**good,"to_addr":"unknown@example.invalid"},False),
                ({**good,"customer_id":"hard"},False)):
                a=FIRST.approval_errors(s,row,knowledge=archive)
                b=FIRST.approval_errors(p,row,repository=store,knowledge=archive)
                assert a==b and (not b)==allowed,(row,a,b)
                counts["full_initial"]+=1
            assert FIRST.approval_errors(p,good,repository=store)==["PG隔离历史档案未提供"]
            counts["full_initial"]+=1
            hard=FIRST.approval_errors(p,sale,repository=store,knowledge=archive)
            assert any("历史收件人限制" in x for x in hard),hard
            counts["full_initial"]+=1
        # Call the exact production approval/dispatch gate, not a replica.
        cases=[
            ({"customer_id":"cad1"},True),
            ({"customer_id":"cad1","task_id":"missing-task"},False),
            ({"customer_id":"cad2","task_id":"purpose-quote"},False),
            ({"customer_id":"cad1","task_id":"purpose-quote","ai_prompt_version":"initial-outreach-fixture"},False),
            ({"customer_id":"cad1","task_id":"purpose-quote","ai_prompt_version":"followup-fixture"},True),
            ({"customer_id":"cad1","task_id":"purpose-manual"},True),
            ({"customer_id":"cad1","task_id":"purpose-bad-parent"},False),
        ]
        for n in (1,2,3,4):
            cid="cad"+str(n)
            a=CAD._confirmed_email_sends(s,cid)
            b=CAD._confirmed_email_sends(p,cid,repository=store)
            assert a==b and len(b)==n,(cid,a,b)
            counts["purpose"]+=1
            for stage in (2,3,4):
                row={"customer_id":cid,"task_id":cid+"-stage"+str(stage),"send_at_beijing":"2030-01-01 09:00"}
                cases.append((row,n==stage-1))
                if n==stage-1:
                    task={"customer_id":cid,"note":"[first_touch="+cid+"-sent1;step="+str(stage)+"]"}
                    due=CAD._stage_expected_due(s,task,stage,a)
                    assert due==CAD._stage_expected_due(p,task,stage,b,repository=store) and due
                    if stage==2:assert due=="2026-12-04 08:00",due
                    early=(dt.datetime.fromisoformat(due)-dt.timedelta(minutes=1)).isoformat(sep=" ",timespec="minutes")
                    cases.extend([({**row,"send_at_beijing":due},True),({**row,"send_at_beijing":early},False),({**row,"send_at_beijing":None},False)])
        with patch.object(EOS.LBC,"PUBLIC_BRAND","lanjing"):
            for row,allowed in cases:
                sq=EOS.task_purpose_errors(s,row)
                pg=EOS.task_purpose_errors(p,row,repository=store)
                assert sq==pg and (not pg)==allowed,(row,sq,pg)
                counts["purpose"]+=1
        for name,allowed in (("good",True),("bad",False),("uncertain",False),("risk",True),
            ("unproven",False),("card",False),("history",True),("reply",True),("later",False),
            ("cool",False),("oldcool",True),("missing",False)):
            row=dict(customer_id="ca",contact_id="con-"+name,to_addr=name+"@example.invalid")
            sq=D.errors(s,row,require_missing=True)
            pg=D.errors(p,row,require_missing=True,repository=store)
            assert sq==pg,(name,sq,pg)
            assert (not pg)==allowed,(name,pg)
            counts["qev"]+=1
        for name,allowed in (("namedcard",True),("cardwrongname",False),("ledgergood",True),
            ("ledgerwrongowner",False),("ledgerwrongemail",False),("ledgerwrongkey",False),
            ("ledgerunresolved",False),("ledgerbadjson",False),("ledgermissing",False),
            ("ledgerblocked",False),("ledgerinvalid",False)):
            row=dict(customer_id="ca",contact_id="con-"+name,to_addr=name+"@example.invalid")
            sq=D.errors(s,row,require_missing=True)
            pg=D.errors(p,row,require_missing=True,repository=store)
            assert sq==pg,(name,sq,pg)
            assert (not pg)==allowed,(name,pg)
            counts["card"]+=1
        for cc in ("good@example.invalid","bad@example.invalid","missing@example.invalid"):
            row=dict(customer_id="ca",to_addr="good@example.invalid",cc=cc)
            assert D.errors(s,row,require_missing=True)==D.errors(p,row,repository=store)
            counts["qev"]+=1
        for name in ("history","reply","later","missing"):
            addr=name+"@example.invalid"
            assert Q.historical_reachability(s,addr,customer_id="ca")==Q.historical_reachability(p,addr,customer_id="ca",repository=store)
            counts["qev"]+=1
        # Same existing-evidence branch as gate, not a writable PG gate.
        gate_existing_checks=0
        for name,expected in (("good",True),("bad",False),("uncertain",False),
                ("history",True),("reply",True),("later",None),("missing",None),
                ("namedcard",True),("ledgerwrongowner",False)):
            addr=name+"@example.invalid"
            ctx=dict(customer_id="ca",contact_id="con-"+name,now=STAMP)
            a=Q._gate_existing_decision(s,addr,EvidenceRepository(s).qev(addr),**ctx)
            b=Q._gate_existing_decision(p,addr,store.qev(addr),repository=store,**ctx)
            assert a==b,(name,a,b)
            assert (b[0]["allowed"] if b[0] is not None else None)==expected,(name,b)
            gate_existing_checks+=1
        print(json.dumps({"qev_gate_existing_evidence_checks":gate_existing_checks}),flush=True)
        # Exercise the original last-chance check on the existing read-only
        # evidence role. This does not enable a Provider transport.
        committed_recipient_checks=0
        for name,expected in (("good",True),("bad",False),("uncertain",False),
                ("history",True),("reply",True),("later",False),("missing",False),
                ("namedcard",True),("ledgerwrongowner",False),("cool",False)):
            addr=name+"@example.invalid"
            ctx=dict(customer_id="ca",contact_id="con-"+name,now=STAMP)
            def check(conn,repository):
                try:
                    Q._require_committed_recipient(conn,addr,repository=repository,**ctx)
                except Q.VerificationBlocked as exc:
                    assert str(exc)=="qev_provider_verification_not_passed"
                    return False
                return True
            assert check(s,EvidenceRepository(s))==check(p,store)==expected,name
            committed_recipient_checks+=1
        try:Q._require_committed_recipient(p,"good@example.invalid",repository=EvidenceRepository(s))
        except ValueError:committed_recipient_checks+=1
        else:raise AssertionError("Cross-connection recipient evidence accepted")
        print(json.dumps({"qev_committed_recipient_checks":committed_recipient_checks}),flush=True)
        for name in ("cool","oldcool"):
            for at in (STAMP,"2026-12-10 06:00:00"):
                assert T.cooldown(s,name+"@example.invalid",at)==T.cooldown(p,name+"@example.invalid",at,repository=store)
                counts["qev"]+=1
        import lanjing_qev_contact_recovery as RECOVERY
        from qev_repository import QEVRepository
        candidate_repo=QEVRepository(p,dialect="postgresql")
        candidate_checks=0
        job={"customer_id":"ca","failed_email":"bad@example.invalid"}
        expected=RECOVERY._candidate_rows(s,job)
        actual=RECOVERY._candidate_rows(p,job,repository=candidate_repo)
        assert [x["id"] for x in actual]==[x["id"] for x in expected] and actual
        candidate_checks+=1
        assert len(actual)<=RECOVERY.MAX_ALTERNATIVES
        candidate_checks+=1
        assert not {x["id"] for x in actual}&{"con-bad","con-cool","con-sales","con-ledgerblocked","con-ledgerinvalid"}
        candidate_checks+=1
        for candidate in actual:
            assert candidate["customer_id"]=="ca" and not candidate["is_do_not_send"]
            candidate_checks+=1
        job={**job,"failed_email":actual[0]["email"]}
        expected=RECOVERY._candidate_rows(s,job)
        selected=RECOVERY._candidate_rows(p,job,repository=candidate_repo)
        assert [x["id"] for x in selected]==[x["id"] for x in expected]
        candidate_checks+=1
        assert all(x["email"]!=job["failed_email"] for x in selected)
        candidate_checks+=1
        assert RECOVERY._candidate_rows(p,{"customer_id":"fixture-absent","failed_email":"bad@example.invalid"},repository=candidate_repo)==[]
        candidate_checks+=1
        counts["qev_candidate_projection"]=candidate_checks
        leg=outbound(LEGACY_MID,sales_owner_user_id="usr_alex",mailbox_account_id="mail_alex_lanjing")
        incoming=inbound()
        scenarios=[(outbound(),True),(leg,True),(incoming,True),
            (outbound(mailbox_account_id="mail-fixture-b"),False),
            (outbound(to_addr="wrong@example.invalid"),False),
            (outbound(contact_id="con-good"),False),
            (outbound(references_json="[]"),False),
            (outbound(body_text="unrelated quote"),False),
            (outbound(subject="New thread"),False),
            (outbound(customer_id="cb"),False),
            (outbound(created_at="2026-01-01"),False),
            ({**leg,"sales_owner_user_id":"usr_fixture_a"},False),
            ({**incoming,"reply_to_inbound_id":"missing"},False),
            ({**incoming,"mailbox_account_id":"mail-fixture-b"},False),
            ({**incoming,"in_reply_to":"<wrong@example.invalid>"},False),
            ({**incoming,"body_text":"fake quote"},False),
            ({**incoming,"references_json":"[]"},False)]
        for row,allowed in scenarios:
            a=A.thread_errors(s,row);b=A.thread_errors(p,row,repository=store)
            assert a==b,(a,b)
            assert (not b)==allowed,b
            counts["thread"]+=1
        form=dict(id="form-draft",customer_id="form",contact_id="form-contact",task_id="form-task",to_addr="form@example.invalid",
            subject="Re: form",body_text="Fixture",created_at=STAMP,send_at_beijing="2026-11-30 10:00",
            ai_metadata_json=json.dumps({"manual_recipient_authorization":{"source":"crm_user_editor","addresses":["form@example.invalid"]}}))
        for row,allowed in ((form,True),({**form,"id":"not-audited"},False),({**form,"contact_id":"con-good"},False),
                            ({**form,"to_addr":"wrong@example.invalid"},False),({**form,"cc":"bad@example.invalid"},False),
                            ({**form,"ai_provider":"codex"},False),({**form,"task_id":"missing"},False)):
            assert WEB.verified_manual_form_response(s,row)==WEB.verified_manual_form_response(p,row,repository=store)==allowed
            counts["form"]+=1
        ref=dt.datetime(2026,11,28,6,tzinfo=HOURS.BJ)
        cases=[
          ({"customer_id":"ca","send_at_beijing":"2026-11-30 08:00"},"schedule",True),
          ({"customer_id":"ca","send_at_beijing":"2026-11-30 07:59"},"schedule",False),
          ({"customer_id":"ca","send_at_beijing":"2026-11-29 09:00"},"schedule",False),
          ({"customer_id":"ca","send_at_beijing":"2026-11-27 09:00"},"schedule",False),
          ({"customer_id":"ca"},"approve",False),
          ({"customer_id":"cb","send_at_beijing":"2026-11-30 10:00"},"approve",False),
          ({"customer_id":"missing","send_at_beijing":"2026-11-30 10:00"},"approve",False),
          ({"customer_id":"us","send_at_beijing":"2026-11-30 22:00"},"schedule",True),
          ({"customer_id":"us","send_at_beijing":"2026-11-30 21:00"},"schedule",False),
          ({"customer_id":"us","send_at_beijing":"2027-07-01 21:00"},"schedule",True),
          ({"customer_id":"ca","send_at_beijing":"2026-11-30 08:00"},"send_now",False),
          (form,"approve",True),(form,"schedule",True),(form,"send_now",False),
          ({**form,"send_at_beijing":"2026-11-27 09:00"},"schedule",False),
          ({**form,"cc":"bad@example.invalid"},"approve",False),
          (incoming,"approve",True)]
        manual={"customer_id":"ca","send_at_beijing":"2026-11-30 02:00","mailbox_account_id":"mail-fixture-a","sales_owner_user_id":"usr_fixture_a"}
        manual["ai_metadata_json"]=json.dumps({"owner_manual_send_time":{"source":"crm_authenticated_editor","beijing_time":manual["send_at_beijing"],"owner":"usr_fixture_a","confirmed_at":STAMP}})
        cases.extend([(manual,"approve",True),(manual,"send_now",False),({**manual,"send_at_beijing":"2026-11-30 03:00"},"approve",False)])
        for row,action,allowed in cases:
            a=HOURS.plan_errors(s,row,action,ref=ref);b=HOURS.plan_errors(p,row,action,ref=ref,repository=store)
            assert a==b,(a,b)
            assert (not b)==allowed,(row,action,b)
            counts["hours"]+=1
        for eid,allowed in (("hold-manual",True),("hold-invalid",False),("hold-qev",False),("hold-info",True),
            ("hold-sales",False),("hold-restricted",False),("hold-replace",False),("hold-noaudit",False),("missing",False)):
            assert HELD.manual_resume_allowed(s,eid)==HELD.manual_resume_allowed(p,eid,repository=store)==allowed,eid
            counts["resume"]+=1
        # Positive history never overrides explicitly invalid provider evidence.
        assert P.exact_parent(p,outbound(),repository=store)["id"]=="sent-parent"
        assert p.execute("SELECT count(*) FROM crm_qev_api_audit").fetchone()[0]==1
    # Internal reader cannot open writer transaction through the evidence port.
    with pool.transaction() as p:
        try:EvidenceRepository(p,dialect="postgresql")
        except RuntimeError:counts["negative"]+=1
        else:raise AssertionError("writer evidence accepted")
    import psycopg
    for statement in ("UPDATE email_outbox SET status='approved' WHERE id='sent-parent'",
        "DELETE FROM crm_qev_verifications","SELECT credential_ref FROM mailbox_transport_profiles"):
        try:
            with pool.transaction() as p:p.execute(statement)
        except psycopg.errors.InsufficientPrivilege:counts["negative"]+=1
        else:raise AssertionError("unexpected evidence privilege")
    # Missing migrated evidence relation must be an error, not "no restriction".
    admin.execute("ALTER TABLE p3_evidence.email_temporary_delivery_failures RENAME TO missing_temp_fixture")
    with pool.transaction(read_only=True) as p:
        try:T.cooldown(p,"good@example.invalid",STAMP,repository=EvidenceRepository(p,dialect="postgresql"))
        except RuntimeError:counts["negative"]+=1
        else:raise AssertionError("missing evidence silently accepted")
    admin.execute("ALTER TABLE p3_evidence.missing_temp_fixture RENAME TO email_temporary_delivery_failures")
    print(json.dumps(counts),flush=True)

def run_writer(admin,pool,authorizer,archive,tmp,identity):
    from contextlib import ExitStack
    from unittest.mock import Mock
    uid="usr_fixture_a"
    account="mail-fixture-a"
    other="usr_fixture_b"
    admin.execute("SET search_path TO p3_evidence,pg_catalog")
    with admin.transaction():
        for u,a,addr,name in ((uid,account,"a@lanjingchemical.com","Fixture Alpha"),
            (other,"mail-fixture-b","b@lanjingchemical.com","Fixture Beta"),
            ("usr_alex","mail_alex_lanjing","alex@lanjingchemical.com","Fixture Admin")):
            admin.execute("UPDATE crm_users SET username=%s,display_name=%s WHERE id=%s",("alexli" if u=="usr_alex" else addr,name,u))
            admin.execute("UPDATE channel_accounts SET address_normalized=%s WHERE id=%s",(addr,a))
            add(admin,"user_channel_bindings",dict(user_id=u,account_id=a,permission="owner",active=1),True)
            add(admin,"mailbox_transport_profiles",dict(mailbox_account_id=a,transport_key="http://127.0.0.1:4193",status="ready"),True)
            add(admin,"email_account_signatures",dict(account_id=a,signature_text=name,signature_html="<div>"+name+"</div>",version=1,show_logo=0,updated_at=STAMP),True)
        add(admin,"customers",dict(id="admin-customer",name="Fixture admin customer",owner_user_id="usr_alex",country="韩国",tz="Asia/Seoul"),True)
        add(admin,"contacts",dict(id="admin-contact",customer_id="admin-customer",name="Fixture",email="adminbuyer@example.invalid",source="fixture",email_mx=1,verified_at=AT,verify_result="通过",is_do_not_send=0),True)
        add(admin,"events",dict(id="admin-touch",customer_id="admin-customer",direction="out",channel="email",event_type="fixture",source="fixture"),True)
        add(admin,"crm_qev_verifications",dict(email="adminbuyer@example.invalid",status="passed",verdict="valid",safe_to_send=1,accept_all=0,role_email=0,disposable=0,checked_at=AT,updated_at=AT),True)
    uploads=tmp/"uploads"
    folder=uploads/uid/"fixture";folder.mkdir(parents=True)
    file=folder/"fixture.txt";file.write_text("Synthetic approved bytes",encoding="utf-8")
    foreign=uploads/other/"fixture";foreign.mkdir(parents=True)
    otherfile=foreign/"fixture.txt";otherfile.write_text("Foreign synthetic file",encoding="utf-8")
    def draft(eid,**kw):
        owner=kw.pop("owner",uid)
        acct=account if owner==uid else "mail_alex_lanjing"
        sig=admin.execute("SELECT signature_text,signature_html,version,show_logo FROM email_account_signatures WHERE account_id=%s",(acct,)).fetchone()
        import hashlib
        sh=hashlib.sha256(json.dumps(dict(sig),sort_keys=True,ensure_ascii=False).encode("utf-8")).hexdigest()
        addr=admin.execute("SELECT address_normalized FROM channel_accounts WHERE id=%s",(acct,)).fetchone()[0]
        row=dict(id=eid,customer_id="ca" if owner==uid else "admin-customer",
            contact_id="con-good" if owner==uid else "admin-contact",
            to_addr="good@example.invalid" if owner==uid else "adminbuyer@example.invalid",
            subject="Fixture supply",body_text="We supply AO-1010.\n\nBest regards,\n"+sig["signature_text"],
            body_html="<p>We supply AO-1010.</p><p>Best regards,</p>"+sig["signature_html"],
            sales_owner_user_id=owner,created_by_user_id=owner,mailbox_account_id=acct,
            sender_identity_hash=MAIL.sender_snapshot_hash({"id":acct,"address_normalized":addr}),
            signature_snapshot_hash=sh,status="awaiting_approval",approval_status="awaiting_approval",
            attachments_json="[]",references_json="[]",send_at_beijing="2030-01-07 09:00",
            created_at=STAMP,updated_at=STAMP,**{})
        row.update(kw)
        row["content_hash"]=EOS.compute_content_hash(row)
        add(admin,"email_outbox",row,True)
        return row
    def request(row,**kw):return DRAFT.ApprovalIn(expected_content_hash=row["content_hash"],**kw)
    def issue(actor,eid,digest):
        import time
        version=admin.execute("SELECT session_version FROM crm_users WHERE id=%s",(actor,)).fetchone()[0]
        with authorizer.transaction() as conn:
            return conn.execute("SELECT issue_session_human_approval(%s,%s,%s,%s,%s,%s)",
                (secrets.token_hex(32),int(time.time()),actor,eid,digest,version)).fetchone()[0]
    def action(row,actor=uid,**kw):
        payload=request(row,**kw)
        ticket=issue(actor,row["id"],payload.expected_content_hash)
        return approve(pool,actor,row["id"],payload,authorization=ticket,knowledge=archive,health_reader=lambda:{})
    def persisted(eid):
        return dict(admin.execute("SELECT * FROM email_outbox WHERE id=%s",(eid,)).fetchone())
    def reject(fn,code=409):
        try:fn()
        except HTTPException as exc:
            assert exc.status_code==code,(exc.status_code,exc.detail)
        else:raise AssertionError("Unexpected approval")
    env=dict(CRM_ACTIVE_COMPANY="LANJING",CRM_OUTBOUND_BRAND="lanjing",
      CRM_EMPLOYEE_SCOPED_WRITES_ENABLED="1",CRM_PERSONAL_APPROVAL_RELEASE_ENABLED="1",
      LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED="1",LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED="1")
    counts=dict(approval=0,resume=0,attachment=0,tracking=0,race=0,permission=0)
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ,env))
        stack.enter_context(patch.object(BRAND,"PUBLIC_BRAND","lanjing"))
        stack.enter_context(patch.object(FILES,"ROOT",uploads))
        # No network call is permitted, even if a future gate regresses.
        stack.enter_context(patch("socket.socket.connect",side_effect=AssertionError("external connection forbidden")))
        # Exercise the reusable isolated app at the original approval URL,
        # with the actual signed gateway protocol and original response shape.
        from fastapi.testclient import TestClient
        import sales_auth_context as AUTH
        import postgres_approval_http as APPROVAL_HTTP
        fixture_secret=secrets.token_urlsafe(32)
        def signed(method,path,body,actor,secret,**kw):
            version=admin.execute("SELECT session_version FROM crm_users WHERE id=%s",(actor,)).fetchone()[0]
            return AUTH.make_nonce_headers(method,path,body,actor,secret,session_version=version,**kw)
        app=APPROVAL_HTTP.create_app(writer=pool,authorizer=authorizer,
            auth_secret=fixture_secret,knowledge=archive,health_reader=lambda:{})
        row=draft("tx-http-auth")
        target="/api/email-outbox/"+row["id"]+"/approve"
        body=json.dumps({"expected_content_hash":row["content_hash"]}).encode()
        headers=signed("POST",target,body,uid,fixture_secret)
        def submit(h=None,b=body,path=target):
            return client.post(path,content=b,headers=h or {})
        with TestClient(app) as client:
            assert submit().status_code==401
            assert submit(AUTH.make_headers("POST",target,body,uid,fixture_secret)).status_code==401
            assert submit({k:v for k,v in headers.items() if k!=AUTH.HDR_NONCE}).status_code==401
            assert submit({**headers,AUTH.HDR_NONCE:"g"*32}).status_code==401
            assert submit({**headers,AUTH.HDR_NONCE:("0" if headers[AUTH.HDR_NONCE][0]!="0" else "1")+headers[AUTH.HDR_NONCE][1:]}).status_code==401
            assert submit({**headers,AUTH.HDR_NONCE:""}).status_code==401
            assert submit({**headers,AUTH.HDR_USER:other}).status_code==401
            assert submit(headers,b=body+b" ").status_code==401
            assert submit(headers,path=target+"?extra=1").status_code==401
            expired=signed("POST",target,body,uid,fixture_secret,
                timestamp=int(__import__("time").time())-AUTH.MAX_SKEW_SECONDS-1)
            assert submit(expired).status_code==401
            other_headers=signed("POST",target,body,other,fixture_secret)
            assert submit(other_headers).status_code==404
            malformed=b"{}"
            assert submit(signed("POST",target,malformed,uid,fixture_secret),b=malformed).status_code==422
            forged_body=json.dumps({"expected_content_hash":row["content_hash"],"approved_by":other}).encode()
            assert submit(signed("POST",target,forged_body,uid,fixture_secret),b=forged_body).status_code==409
            assert persisted(row["id"])["status"]=="awaiting_approval"
            admin.execute("UPDATE crm_users SET status='suspended' WHERE id=%s",(uid,))
            assert submit(headers).status_code==403
            admin.execute("UPDATE crm_users SET status='active' WHERE id=%s",(uid,))
            assert submit(headers).status_code==409
            fresh=signed("POST",target,body,uid,fixture_secret,timestamp=int(headers[AUTH.HDR_TIME]))
            assert fresh[AUTH.HDR_MAC]!=headers[AUTH.HDR_MAC]
            assert fresh[AUTH.HDR_NONCE]!=headers[AUTH.HDR_NONCE]
            headers=fresh
            response=submit(headers)
            assert response.status_code==200,response.text
            assert response.json()=={"ok":True,"email_id":row["id"],
                "approved_content_hash":row["content_hash"],"attachment_receipt":None,
                "previous_attachment_receipt_archived":False,"remote_queued":False,"email_sent":False}
            assert response.headers["Cache-Control"]=="no-store,max-age=0"
            assert EOS.approval_valid(persisted(row["id"]))
            assert submit(headers).status_code==409
            # No co-mounted send/schedule or other mutating routes.
            assert submit(headers,path=target+"-and-schedule").status_code==404
            assert client.get("/docs").status_code==404
            assert submit(headers,b=b"x"*(APPROVAL_HTTP.MAX_BODY+1)).status_code==413
            assert len([r for r in app.routes if getattr(r,"methods",None)])==1
            # Failure injection at the service boundary: a commit transport
            # failure can be ambiguous. Do not replay it or imply success.
            row2=draft("tx-http-unknown")
            path2="/api/email-outbox/"+row2["id"]+"/approve"
            body2=json.dumps({"expected_content_hash":row2["content_hash"]}).encode()
            h2=signed("POST",path2,body2,uid,fixture_secret)
            from postgres_runtime_pool import OutcomeUnknown
            with patch.object(APPROVAL_HTTP.TX,"approve",side_effect=OutcomeUnknown("synthetic ambiguous commit")) as call:
                result=submit(h2,b=body2,path=path2)
                assert result.status_code==409
                assert result.json()["code"]=="approval_outcome_unknown"
                assert result.json()["retry_automatically"] is False
                call.assert_called_once()
            assert persisted(row2["id"])["status"]=="awaiting_approval"
            assert submit(h2,b=body2,path=path2).status_code==409
            h2=signed("POST",path2,body2,uid,fixture_secret,timestamp=int(h2[AUTH.HDR_TIME]))
            from psycopg.errors import LockNotAvailable
            with patch.object(APPROVAL_HTTP.TX,"approve",side_effect=LockNotAvailable("synthetic lock timeout")) as call:
                result=submit(h2,b=body2,path=path2)
                assert result.status_code==503
                assert result.json()["retry_automatically"] is False
                call.assert_called_once()
            assert persisted(row2["id"])["status"]=="awaiting_approval"
            assert submit(h2,b=body2,path=path2).status_code==409
            h2=signed("POST",path2,body2,uid,fixture_secret,timestamp=int(h2[AUTH.HDR_TIME]))
            with patch.dict(os.environ,{"CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"0"}):
                assert submit(h2,b=body2,path=path2).status_code==409
            assert persisted(row2["id"])["status"]=="awaiting_approval"
            assert submit(h2,b=body2,path=path2).status_code==409
            h2=signed("POST",path2,body2,uid,fixture_secret,timestamp=int(h2[AUTH.HDR_TIME]))
            assert submit(h2,b=body2,path=path2).status_code==200
        # The same factory cannot accidentally mount on ordinary connections,
        # swap the issuer/writer roles, or run with test mode disabled.
        for w,a in ((object(),authorizer),(authorizer,pool),(pool,pool)):
            try:APPROVAL_HTTP.create_app(writer=w,authorizer=a,auth_secret=fixture_secret,
                knowledge=archive,health_reader=lambda:{})
            except ValueError:pass
            else:raise AssertionError("Invalid approval service boundary")
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            try:APPROVAL_HTTP.create_app(writer=pool,authorizer=authorizer,
                auth_secret=fixture_secret,knowledge=archive,health_reader=lambda:{})
            except RuntimeError:pass
            else:raise AssertionError("Production endpoint enabled")
        counts["signed_http_fixture"]=11
        counts["original_approval_http_contract"]=12
        counts["signed_request_replay"]=4
        counts["signed_nonce"]=6
        # Real gateway login/session/forwarding code, no network and no live
        # identities. Authentication and approval use the same private PG.
        import auth_gateway as GATE
        import httpx
        forwarded=[]
        class CaptureTransport(httpx.ASGITransport):
            async def handle_async_request(self,request):
                forwarded.append((request.method,request.url.raw_path.decode(),
                                  await request.aread(),dict(request.headers)))
                return await super().handle_async_request(request)
        gateway_args=dict(username="alexli",password="fixture-password",
            session_secret=fixture_secret,multi_user=True,
            pg_identity=identity,user_password_resolver=lambda _: "fixture-password",
            upstream_base_url="http://isolated.invalid",isolated_pg_approval=True)
        gw=GATE.create_app(**gateway_args,upstream_transport=CaptureTransport(app=app))
        from postgres_gateway_identity import IdentityRepository,IdentityUnavailable
        import psycopg
        identity_checks=0
        assert identity.lookup(user_id=uid)["username"]=="a@lanjingchemical.com"
        assert identity.lookup(username="a@lanjingchemical.com")["id"]==uid
        assert identity.lookup(username="absent@example.invalid") is None
        assert identity.alex_alias("ALEX@LANJINGCHEMICAL.COM")["id"]=="usr_alex"
        assert identity.alex_alias("other") is None
        identity_checks+=5
        for invalid_pool in (pool,authorizer):
            try:IdentityRepository(invalid_pool)
            except ValueError:identity_checks+=1
            else:raise AssertionError("Identity repository accepted business role")
        for statement in (
            "SELECT * FROM email_outbox",
            "SELECT * FROM approval_request_authorizations",
            "UPDATE crm_users SET session_version=session_version+1",
            "SELECT issue_human_approval('usr_fixture_a','fixture','"+"0"*64+"')",
        ):
            try:
                with identity.pool.transaction() as conn:conn.execute(statement)
            except psycopg.errors.InsufficientPrivilege:identity_checks+=1
            else:raise AssertionError("Identity role exceeded scope")
        gate_row=draft("tx-gateway-auth")
        gate_path="/api/email-outbox/"+gate_row["id"]+"/approve"
        gate_body=json.dumps({"expected_content_hash":gate_row["content_hash"]}).encode()
        with TestClient(gw,base_url="https://fixture.invalid",follow_redirects=False) as client, \
                patch.object(AUTH,"lookup_user",side_effect=AssertionError("SQLite lookup forbidden")), \
                patch.object(AUTH,"lookup_alex_login_alias",side_effect=AssertionError("SQLite alias forbidden")):
            assert client.post(gate_path,content=gate_body).status_code==401
            assert not forwarded
            assert client.post("/_auth/login",data={"username":"alex","password":"wrong"}).status_code==401
            assert client.post("/_auth/login",data={"username":"alex","password":"fixture-password"}).status_code==303
            assert GATE._read_multi_session(client.cookies[GATE.DEFAULT_SESSION_COOKIE],secret=fixture_secret)[0]=="usr_alex"
            assert client.post("/_auth/login",data={"username":"a","password":"fixture-password"}).status_code==303
            identity_checks+=3
            assert client.post("/_auth/login",data={"username":"a@lanjingchemical.com","password":"fixture-password"}).status_code==303
            assert client.post(gate_path,content=gate_body,headers={"origin":"https://hostile.invalid"}).status_code==403
            assert client.post(gate_path,content=gate_body,headers={"authorization":"Bearer fake"}).status_code==403
            assert client.post(gate_path+"-and-schedule",content=gate_body).status_code==404
            assert client.get("/api/my/crm-api-tokens").status_code==404
            assert not forwarded
            result=client.post(gate_path,content=gate_body,headers={
                AUTH.HDR_USER:other,AUTH.HDR_NONCE:"0"*32,AUTH.HDR_MAC:"0"*64,
                AUTH.HDR_TIME:"1","origin":"https://fixture.invalid"})
            assert result.status_code==200,result.text
            assert len(forwarded)==1
            method,path,raw,header=forwarded[-1]
            assert AUTH.verify_nonce_headers(method,path,raw,header,fixture_secret)==uid
            assert header[AUTH.HDR_NONCE]!="0"*32 and "cookie" not in header
            assert EOS.approval_valid(persisted(gate_row["id"]))
            with TestClient(app) as backend:
                assert backend.post(path,content=raw,headers=header).status_code==409
            # Authenticated other employee still cannot approve this owner's draft.
            foreign_row=draft("tx-gateway-cross")
            foreign_path="/api/email-outbox/"+foreign_row["id"]+"/approve"
            assert client.post("/_auth/login",data={"username":"b@lanjingchemical.com","password":"fixture-password"}).status_code==303
            assert client.post(foreign_path,json={"expected_content_hash":foreign_row["content_hash"]}).status_code==404
            assert persisted(foreign_row["id"])["status"]=="awaiting_approval"
            assert client.post("/_auth/login",data={"username":"a@lanjingchemical.com","password":"fixture-password"}).status_code==303
            before=len(forwarded)
            with patch.object(APPROVAL_HTTP.TX,"approve",side_effect=OutcomeUnknown("fixture")) as call:
                result=client.post(foreign_path,json={"expected_content_hash":foreign_row["content_hash"]})
                assert result.status_code==409 and result.json()["retry_automatically"] is False
                call.assert_called_once()
            assert len(forwarded)==before+1
            with patch.object(identity,"lookup",side_effect=IdentityUnavailable("synthetic unavailable")):
                assert client.post(foreign_path,json={"expected_content_hash":foreign_row["content_hash"]}).status_code==503
                assert client.post("/_auth/login",data={"username":"a","password":"fixture-password"}).status_code==503
            assert len(forwarded)==before+1
            identity_checks+=2
            with admin.transaction():
                admin.execute("UPDATE crm_users SET status='suspended' WHERE id=%s",(uid,))
            assert client.post(foreign_path,json={"expected_content_hash":foreign_row["content_hash"]}).status_code==401
            assert client.post("/_auth/login",data={"username":"a","password":"fixture-password"}).status_code==401
            assert len(forwarded)==before+1
            with admin.transaction():
                admin.execute("UPDATE crm_users SET status='active' WHERE id=%s",(uid,))
            identity_checks+=2
            # A revoked browser session cannot mint another signed request.
            with admin.transaction():
                admin.execute("UPDATE crm_users SET session_version=session_version+1 WHERE id=%s",(uid,))
            before=len(forwarded)
            assert client.post(foreign_path,json={"expected_content_hash":foreign_row["content_hash"]}).status_code==401
            assert len(forwarded)==before
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            try:GATE.create_app(**gateway_args,upstream_transport=CaptureTransport(app=app))
            except RuntimeError:pass
            else:raise AssertionError("Production gateway opt-in accepted")
        try:GATE.create_app(**gateway_args,upstream_transport=httpx.MockTransport(lambda _:httpx.Response(200)))
        except RuntimeError:pass
        else:raise AssertionError("Non-ASGI approval transport accepted")
        try:GATE.create_app(**{**gateway_args,"users_db_path":str(tmp/"outside"/"db.sqlite")},
                            upstream_transport=CaptureTransport(app=app))
        except RuntimeError:pass
        else:raise AssertionError("Identity fixture boundary accepted invalid path")
        counts["gateway_pg_contract"]=12
        counts["native_pg_identity"]=identity_checks
        # Competing requests use separate database connections, not a
        # process-local cache. Only one can mint a ticket for this assertion.
        import hashlib,time,psycopg
        replay_row=draft("tx-replay-race")
        fp=hashlib.sha256(b"synthetic replay race").hexdigest()
        epoch=int(time.time())
        version=admin.execute("SELECT session_version FROM crm_users WHERE id=%s",(uid,)).fetchone()[0]
        barrier=threading.Barrier(2)
        def race_issue():
            barrier.wait()
            with authorizer.transaction() as c:
                return c.execute("SELECT issue_session_human_approval(%s,%s,%s,%s,%s,%s)",
                    (fp,epoch,uid,replay_row["id"],replay_row["content_hash"],version)).fetchone()[0]
        with ThreadPoolExecutor(max_workers=2) as ex:
            futures=[ex.submit(race_issue) for _ in range(2)]
            tickets=[f.result(timeout=10) for f in futures]
        assert sum(t is not None for t in tickets)==1
        assert admin.execute("SELECT count(*) FROM approval_signed_requests WHERE fingerprint=%s",(fp,)).fetchone()[0]==1
        counts["signed_request_replay"]+=1
        for connection in (pool,authorizer):
            try:
                with connection.transaction() as c:
                    c.execute("DELETE FROM approval_signed_requests")
            except psycopg.errors.InsufficientPrivilege:
                counts["signed_request_replay"]+=1
            else:raise AssertionError("Replay evidence unexpectedly mutable")
        try:
            with authorizer.transaction() as c:
                c.execute("SELECT issue_session_human_approval(%s,%s,%s,%s,%s,%s)",
                    ("a"*64,epoch-46,uid,replay_row["id"],replay_row["content_hash"],version))
        except psycopg.errors.InsufficientPrivilege:
            counts["signed_request_replay"]+=1
        else:raise AssertionError("Expired database assertion unexpectedly accepted")
        import uuid
        row=draft("tx-ticket")
        sibling=draft("tx-ticket-other")
        def call_ticket(ticket):
            return approve(pool,uid,row["id"],request(row),authorization=ticket,knowledge=archive,health_reader=lambda:{})
        for ticket in (None,uuid.uuid4(),issue(other,row["id"],row["content_hash"]),
                       issue(uid,sibling["id"],row["content_hash"]),issue(uid,row["id"],"0"*64)):
            reject(lambda:call_ticket(ticket),403)
        expired=issue(uid,row["id"],row["content_hash"])
        admin.execute("UPDATE approval_request_authorizations SET expires_at=clock_timestamp()-interval '1 second' WHERE token=%s",(expired,))
        reject(lambda:call_ticket(expired),403)
        stranded=issue(uid,row["id"],row["content_hash"])
        with pool.transaction() as c:
            assert c.execute("SELECT bind_human_approval(%s,%s,%s,%s)",(stranded,uid,row["id"],row["content_hash"])).fetchone()[0]
        reject(lambda:call_ticket(stranded),403)
        assert persisted(row["id"])["status"]=="awaiting_approval"
        ticket=issue(uid,row["id"],row["content_hash"])
        with pool.transaction() as c:
            # A ticket cannot be applied before binding, used for another
            # digest, or rebind a normal employee's nonlegacy draft.
            def apply(digest):
                return c.execute("SELECT apply_human_approval(%s,%s,%s,%s,%s,%s)",
                    (ticket,uid,row["id"],account,digest,STAMP)).fetchone()[0]
            assert not apply(row["content_hash"])
            assert c.execute("SELECT bind_human_approval(%s,%s,%s,%s)",(ticket,uid,row["id"],row["content_hash"])).fetchone()[0]
            assert not apply("0"*64)
            assert not c.execute("SELECT rebind_human_approval(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (ticket,uid,row["id"],account,row["content_hash"],"1"*64,"2"*64,"3"*64,STAMP)).fetchone()[0]
        # Fresh explicit approval consumes exactly one ticket.
        ticket=issue(uid,row["id"],row["content_hash"])
        assert call_ticket(ticket)["ok"]
        assert admin.execute("SELECT consumed_at IS NOT NULL FROM approval_request_authorizations WHERE token=%s",(ticket,)).fetchone()[0]
        with pool.transaction() as c:
            assert not c.execute("SELECT bind_human_approval(%s,%s,%s,%s)",(ticket,uid,row["id"],row["content_hash"])).fetchone()[0]
        counts["one_time_authorization"]=12
        import psycopg
        for sql_text in (
            "UPDATE email_outbox SET status='approved' WHERE id='tx-ticket-other'",
            "UPDATE email_outbox SET approved_by_user_id='usr_fixture_a' WHERE id='tx-ticket-other'",
            "UPDATE email_outbox SET content_hash='changed' WHERE id='tx-ticket-other'",
            "UPDATE email_outbox SET signature_snapshot_hash='changed' WHERE id='tx-ticket-other'",
            "SELECT token FROM approval_request_authorizations",
            "UPDATE approval_request_authorizations SET consumed_at=NULL",
            "SELECT issue_human_approval('usr_fixture_a','tx-ticket-other',repeat('0',64))"):
            try:
                with pool.transaction() as c:c.execute(sql_text)
            except psycopg.errors.InsufficientPrivilege:counts["one_time_authorization"]+=1
            else:raise AssertionError("Writer bypassed approval authorization")
        for sql_text in (
            "SELECT id FROM email_outbox",
            "SELECT token FROM approval_request_authorizations",
            "SELECT apply_human_approval(NULL,'x','x','x','x','x')"):
            try:
                with authorizer.transaction() as c:c.execute(sql_text)
            except psycopg.errors.InsufficientPrivilege:counts["one_time_authorization"]+=1
            else:raise AssertionError("Issuer unexpectedly accessed approval data")
        good=draft("tx-good")
        result=action(good);assert result["ok"] and not result["remote_queued"] and not result["email_sent"]
        assert EOS.approval_valid(persisted(good["id"]));counts["approval"]+=1
        reject(lambda:action(good));counts["approval"]+=1
        for label,changes in (("bad-recipient",dict(to_addr="bad@example.invalid")),
            ("bad-owner",dict(sender_identity_hash="bad")),
            ("bad-closing",dict(body_text="No signoff")),
            ("bad-thread",dict(in_reply_to="<forged@example.invalid>")),
            ("unknown-grade",dict(ai_provider="http",ai_metadata_json='{"trial_inquiry_only":true}',body_text="We supply UV-99999.\n\nBest regards,\nFixture Alpha"))):
            row=draft("tx-"+label,**changes)
            reject(lambda:action(row));assert persisted(row["id"])["status"]=="awaiting_approval"
            counts["approval"]+=1
        row=draft("tx-other")
        reject(lambda:action(row,actor=other),404)
        reject(lambda:action(row,approved_by=other))
        reject(lambda:approve(pool,uid,row["id"],DRAFT.ApprovalIn(expected_content_hash="0"*64),authorization=issue(uid,row["id"],"0"*64),knowledge=archive,health_reader=lambda:{}))
        assert persisted(row["id"])["status"]=="awaiting_approval";counts["permission"]+=3
        # Exercise the actual approval entry point after authorization changes.
        # All mutations are synthetic fixture setup, never production data.
        row=draft("tx-revoked")
        admin.execute("UPDATE user_channel_bindings SET active=0 WHERE account_id=%s AND user_id=%s",(account,uid))
        reject(lambda:action(row),403)
        admin.execute("UPDATE user_channel_bindings SET active=1 WHERE account_id=%s AND user_id=%s",(account,uid))
        admin.execute("UPDATE crm_users SET status='suspended' WHERE id=%s",(uid,))
        reject(lambda:action(row),403)
        admin.execute("UPDATE crm_users SET status='active' WHERE id=%s",(uid,))
        admin.execute("UPDATE customers SET owner_user_id=%s WHERE id='ca'",(other,))
        reject(lambda:action(row),403)
        admin.execute("UPDATE customers SET owner_user_id=%s WHERE id='ca'",(uid,))
        assert persisted(row["id"])["status"]=="awaiting_approval"
        assert not persisted(row["id"])["approved_at"]
        counts["permission"]+=3
        row=draft("tx-existing-intent")
        add(admin,"personal_email_immediate_intents",dict(email_id=row["id"],sales_owner_user_id=uid,
            mailbox_account_id=account,approved_content_hash=row["content_hash"],state="needs_reconcile",
            created_at=STAMP,changed_at=STAMP),True)
        reject(lambda:action(row))
        reject(lambda:change_review_hold(pool,uid,row["id"],held=True))
        assert persisted(row["id"])["status"]=="awaiting_approval"
        counts["permission"]+=2
        # Internal approval SQL login has no provider, dispatch, credential,
        # customer-ownership, or content-editor mutation privileges.
        import psycopg
        for statement in (
            "UPDATE crm_qev_verifications SET safe_to_send=1",
            "UPDATE customers SET owner_user_id='usr_fixture_b' WHERE id='ca'",
            "UPDATE email_outbox SET body_text='fixture' WHERE id='tx-revoked'",
            "UPDATE email_outbox SET smtp_message_id='fixture' WHERE id='tx-revoked'",
            "UPDATE personal_email_immediate_intents SET state='settled'",
            "SELECT credential_ref FROM mailbox_transport_profiles",
            "DELETE FROM personal_email_attachment_receipt_history"):
            try:
                with pool.transaction() as c:c.execute(statement)
            except psycopg.errors.InsufficientPrivilege:counts["permission"]+=1
            else:raise AssertionError("Unexpected approval role privilege")
        row=draft("tx-admin",owner="usr_alex")
        assert action(row,actor="usr_alex")["ok"];counts["approval"]+=1
        # Dedicated synthetic owner self-test. The real fixed destination
        # is never used in the private database or any outbound operation.
        import lanjing_internal_delivery_selftest as SELFTEST
        sid,cid,addr="selftest-fixture","selftest-contact","internal-test@example.invalid"
        add(admin,"customers",dict(id=sid,name="Synthetic internal test",owner_user_id="usr_alex",country="中国",tz="Asia/Shanghai"),True)
        add(admin,"contacts",dict(id=cid,customer_id=sid,name="Fixture",email=addr,source="fixture",email_mx=1,verified_at=AT,verify_result="通过",is_do_not_send=0),True)
        def selfdraft(label,**changes):
            fields=dict(owner="usr_alex",customer_id=sid,contact_id=cid,to_addr=addr,
                subject="CRM 4193 End-to-End Test # synthetic",
                ai_metadata_json=json.dumps({"manual_recipient_authorization":{
                    "source":"crm_user_editor","addresses":[addr]}}))
            fields.update(changes)
            return draft("tx-selftest-"+label,**fields)
        counts["owner_selftest"]=0
        with patch.object(SELFTEST,"_SCOPE",(sid,cid,addr)):
            row=selfdraft("ok")
            assert SELFTEST.is_selftest(row)
            assert action(row,actor="usr_alex")["ok"]
            assert EOS.approval_valid(persisted(row["id"]))
            counts["owner_selftest"]+=1
            for label,changes in (
                ("ordinary",dict(subject="Ordinary prospect email")),
                ("no-auth",dict(ai_metadata_json="{}")),
                ("cc",dict(cc="bad@example.invalid")),
                ("no-identity",dict(sender_identity_hash=None)),
                ("wrong-contact",dict(contact_id="admin-contact")),
                ("past",dict(send_at_beijing="2020-01-01 09:00")),
                ("offset",dict(send_at_beijing="2030-01-07T09:00:00+08:00"))):
                row=selfdraft(label,**changes)
                reject(lambda:action(row,actor="usr_alex"))
                assert persisted(row["id"])["status"]=="awaiting_approval"
                counts["owner_selftest"]+=1
            # The dedicated test exemption is not an exemption from explicit
            # contact suppression, known-invalid QEV or temporary cooldown.
            row=selfdraft("dnc")
            admin.execute("UPDATE contacts SET is_do_not_send=1 WHERE id=%s",(cid,))
            reject(lambda:action(row,actor="usr_alex"))
            admin.execute("UPDATE contacts SET is_do_not_send=0 WHERE id=%s",(cid,))
            counts["owner_selftest"]+=1
            row=selfdraft("invalid")
            add(admin,"crm_qev_verifications",dict(email=addr,status="failed",verdict="invalid",safe_to_send=0,
                accept_all=0,role_email=0,disposable=0,checked_at=AT,updated_at=AT),True)
            reject(lambda:action(row,actor="usr_alex"))
            admin.execute("DELETE FROM crm_qev_verifications WHERE email=%s",(addr,))
            counts["owner_selftest"]+=1
            row=selfdraft("cooldown")
            add(admin,"email_temporary_delivery_failures",dict(id="selftest-cooldown",recipient=addr,status_code="4.2.2",
                occurred_at=STAMP,imap_folder="INBOX",imap_uid="999991",created_at=STAMP),True)
            reject(lambda:action(row,actor="usr_alex"))
            admin.execute("DELETE FROM email_temporary_delivery_failures WHERE id='selftest-cooldown'")
            counts["owner_selftest"]+=1
            row=selfdraft("time")
            with pool.transaction() as p:
                store=Store(p)
                # The timing exception must still disallow send-now and
                # reject a plan exactly two minutes from the reference.
                ref=dt.datetime(2030,1,7,8,58,tzinfo=HOURS.BJ)
                assert HOURS.plan_errors(p,row,"send_now",ref=ref,repository=store)
                assert HOURS.plan_errors(p,row,"approve",ref=ref,repository=store)
                assert not HOURS.plan_errors(p,row,"approve",ref=ref-dt.timedelta(seconds=1),repository=store)
            counts["owner_selftest"]+=3
        row=draft("tx-release-off")
        with patch.dict(os.environ,{"CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"0"}):reject(lambda:action(row))
        counts["permission"]+=1
        row=draft("tx-held")
        receipt_scope=0
        for statement in (
            "UPDATE email_outbox SET review_held_at='forbidden'",
            "UPDATE email_outbox SET updated_at='forbidden'",
            "UPDATE lanjing_generic_draft_reviews SET state='released'",
            "INSERT INTO change_log(entity) VALUES('forbidden')",
            "INSERT INTO personal_email_attachment_receipts(email_id) VALUES('forbidden')",
            "DELETE FROM personal_email_attachment_receipts",
            "INSERT INTO personal_email_attachment_receipt_history(email_id) VALUES('forbidden')",
        ):
            try:
                with pool.transaction() as c:c.execute(statement)
            except psycopg.errors.InsufficientPrivilege:receipt_scope+=1
            else:raise AssertionError("Direct receipt/review/audit write allowed")
        with pool.transaction() as c:
            assert not c.execute("SELECT change_approval_review_hold(%s,%s,true,%s)",(other,row["id"],STAMP)).fetchone()[0]
        receipt_scope+=1
        assert change_review_hold(pool,uid,row["id"],held=True)["changed"]==1
        reject(lambda:action(row))
        assert change_review_hold(pool,uid,row["id"],held=False)["changed"]==1
        assert persisted(row["id"])["status"]=="awaiting_approval"
        assert not persisted(row["id"])["approved_at"]
        assert admin.execute("SELECT count(*) FROM change_log WHERE entity_id=%s AND field='review_held_at' AND actor=%s",(row["id"],uid)).fetchone()[0]==2
        receipt_scope+=1
        counts["resume"]+=3
        row=draft("tx-hard-held",review_held_at=STAMP)
        add(admin,"change_log",dict(entity="email_outbox",entity_id=row["id"],field="review_held_at",new_value=STAMP,
            actor="qev_delivery_policy",reason="QEV invalid",changed_at=STAMP),True)
        reject(lambda:change_review_hold(pool,uid,row["id"],held=False))
        with pool.transaction() as c:
            assert not c.execute("SELECT change_approval_review_hold(%s,%s,false,%s)",(uid,row["id"],STAMP)).fetchone()[0]
        receipt_scope+=1
        assert persisted(row["id"])["review_held_at"]==STAMP;counts["resume"]+=1
        row=draft("tx-file",attachments_json=json.dumps([str(file)]))
        ticket=issue(uid,row["id"],row["content_hash"])
        for statement,args in (
            ("SELECT freeze_approval_receipt(%s,%s,%s,%s,%s)",(ticket,uid,row["id"],"[]","0"*64)),
            ("SELECT archive_approval_receipt(%s,%s,%s)",(ticket,uid,row["id"])),
            ("SELECT remove_archived_approval_receipt(%s,%s,%s)",(ticket,uid,row["id"])),
        ):
            try:
                with pool.transaction() as c:c.execute(statement,args)
            except psycopg.errors.InsufficientPrivilege:receipt_scope+=1
            else:raise AssertionError("Receipt mutation accepted before approval")
        try:
            with pool.transaction() as c:
                assert c.execute("SELECT bind_human_approval(%s,%s,%s,%s)",(ticket,uid,row["id"],row["content_hash"])).fetchone()[0]
                assert c.execute("SELECT apply_human_approval(%s,%s,%s,%s,%s,%s)",(ticket,uid,row["id"],account,row["content_hash"],STAMP)).fetchone()[0]
        except psycopg.errors.CheckViolation:receipt_scope+=1
        else:raise AssertionError("Approval committed without required attachment receipt")
        assert persisted(row["id"])["status"]=="awaiting_approval"
        assert not admin.execute("SELECT 1 FROM personal_email_attachment_receipts WHERE email_id=%s",(row["id"],)).fetchone()
        counts["receipt_review_scope"]=receipt_scope
        res=action(row)
        assert res["attachment_receipt"]["attachment_count"]==1
        with pool.transaction() as c:
            store=Store(c);assert FILES.verify_at_dispatch(c,store.mine(uid,row["id"]),repository=store)
        counts["attachment"]+=1
        file.write_text("Changed synthetic bytes",encoding="utf-8")
        with pool.transaction() as c:
            store=Store(c)
            try:FILES.verify_at_dispatch(c,store.mine(uid,row["id"]),repository=store)
            except FILES.AttachmentReceiptError:counts["attachment"]+=1
            else:raise AssertionError("Changed bytes accepted")
        # Reapproval after a synthetic unsent edit archives the original
        # receipt exactly once. Failure after rotation restores both rows.
        row=draft("tx-rotate",attachments_json=json.dumps([str(file)]))
        assert action(row)["ok"]
        old_receipt=dict(admin.execute("SELECT * FROM personal_email_attachment_receipts WHERE email_id=%s",(row["id"],)).fetchone())
        row["body_text"]="Edited fixture.\n\nBest regards,\nFixture Alpha"
        row["body_html"]="<p>Edited fixture.</p><p>Best regards,</p><div>Fixture Alpha</div>"
        row["content_hash"]=EOS.compute_content_hash(row)
        admin.execute("""UPDATE email_outbox SET body_text=%s,body_html=%s,content_hash=%s,
            status='awaiting_approval',approval_status='awaiting_approval',approved_at=NULL,
            approved_content_hash=NULL,approved_by=NULL,approved_by_user_id=NULL WHERE id=%s""",
            (row["body_text"],row["body_html"],row["content_hash"],row["id"]))
        file.write_text("New synthetic bytes for reapproval",encoding="utf-8")
        with patch.object(FILES,"verify_at_dispatch",side_effect=FILES.AttachmentReceiptError("synthetic rotation failure")):
            try:action(row)
            except FILES.AttachmentReceiptError:pass
            else:raise AssertionError("Receipt rotation committed after failure")
        assert dict(admin.execute("SELECT * FROM personal_email_attachment_receipts WHERE email_id=%s",(row["id"],)).fetchone())==old_receipt
        assert not admin.execute("SELECT 1 FROM personal_email_attachment_receipt_history WHERE email_id=%s",(row["id"],)).fetchone()
        assert persisted(row["id"])["status"]=="awaiting_approval"
        counts["attachment"]+=1
        assert action(row)["previous_attachment_receipt_archived"]
        frozen=dict(admin.execute("SELECT * FROM personal_email_attachment_receipt_history WHERE email_id=%s",(row["id"],)).fetchone())
        assert all(frozen[k]==old_receipt[k] for k in ("email_id","mailbox_account_id","sales_owner_user_id","approved_by_user_id","approved_content_hash","approval_timestamp","manifest_json","manifest_hash"))
        assert admin.execute("SELECT count(*) FROM personal_email_attachment_receipt_history WHERE email_id=%s",(row["id"],)).fetchone()[0]==1
        new_receipt=dict(admin.execute("SELECT * FROM personal_email_attachment_receipts WHERE email_id=%s",(row["id"],)).fetchone())
        assert new_receipt["manifest_hash"]!=old_receipt["manifest_hash"] and new_receipt["approved_content_hash"]==row["content_hash"]
        counts["attachment"]+=1
        row=draft("tx-foreign-file",attachments_json=json.dumps([str(otherfile)]))
        try:action(row)
        except FILES.AttachmentReceiptError:pass
        else:raise AssertionError("Foreign file approved")
        assert persisted(row["id"])["status"]=="awaiting_approval"
        assert not admin.execute("SELECT 1 FROM personal_email_attachment_receipts WHERE email_id=%s",(row["id"],)).fetchone()
        counts["attachment"]+=1
        row=draft("tx-missing-file",attachments_json=json.dumps([str(folder/"missing.txt")]))
        reject(lambda:action(row));counts["attachment"]+=1
        # The original migration proof is exact-byte, not a visible-footer
        # heuristic. Rebinding and a subsequent gate failure roll back together.
        admin.execute("UPDATE email_account_signatures SET signature_text=%s,signature_html=%s WHERE account_id='mail_alex_lanjing'",
            ("Fixture Admin alex@lanjingchemical.com","<div>Fixture Admin alex@lanjingchemical.com</div>"))
        for label,valid,bad in (("legacy",True,False),("legacy-fake",False,False),("legacy-rollback",True,True)):
            row=draft("tx-"+label,owner="usr_alex",sender_identity_hash=None,signature_snapshot_hash=None,
                      body_text="We supply AO-1010.\n\nBest regards,\n\nFixture Admin alex@lanjingchemical.com",
                      body_html="<p>We supply AO-1010.</p><p>Best regards,</p><div>Fixture Admin alex@lanjingchemical.com</div>")
            proof=EOS.compute_content_hash({**row,"mailbox_account_id":None,"sales_owner_user_id":None})
            if bad:
                admin.execute("UPDATE crm_qev_verifications SET verdict='invalid',status='failed',safe_to_send=0 WHERE email='adminbuyer@example.invalid'")
            metadata=json.dumps({"step6_migrated_legacy":{"old_queue_status":"cancelled",
                "original_send_at_beijing":row["send_at_beijing"],"approved_content_hash":proof if valid else "0"*64,
                "original_mail_msgid":"fixture-old-job"}})
            admin.execute("UPDATE email_outbox SET ai_metadata_json=%s WHERE id=%s",(metadata,row["id"]))
            if valid and not bad:
                assert action(row,actor="usr_alex")["ok"]
                saved=persisted(row["id"])
                assert EOS.approval_valid(saved) and saved["content_hash"]!=row["content_hash"]
                assert saved["body_text"]==row["body_text"] and saved["body_html"]==row["body_html"]
            else:
                reject(lambda:action(row,actor="usr_alex"))
                saved=persisted(row["id"])
                assert saved["status"]=="awaiting_approval" and not saved["sender_identity_hash"] and saved["content_hash"]==row["content_hash"]
            if bad:
                admin.execute("UPDATE crm_qev_verifications SET verdict='valid',status='passed',safe_to_send=1 WHERE email='adminbuyer@example.invalid'")
            counts["approval"]+=1
        # Missing account signature may be initialized ONLY from exact
        # legacy content proof. A later failure must roll back the insertion.
        legacy_text="Fixture Admin alex@lanjingchemical.com"
        legacy_html="<div>"+legacy_text+"</div>"
        add(admin,"email_signature_settings",dict(company_id="LANJING",signature_text=legacy_text,
            signature_html=legacy_html,show_logo=0,version=1,updated_at=STAMP),True)
        admin.execute("DELETE FROM email_account_signatures WHERE account_id='mail_alex_lanjing'")
        # draft() reads the active signature, so build the old unsigned row
        # with the original authored bytes before clearing the account signature.
        for label,bad in (("legacy-init-rollback",True),("legacy-init",False)):
            add(admin,"email_account_signatures",dict(account_id="mail_alex_lanjing",signature_text=legacy_text,
                signature_html=legacy_html,version=1,show_logo=0,updated_at=STAMP),True)
            row=draft("tx-"+label,owner="usr_alex",sender_identity_hash=None,signature_snapshot_hash=None,
                body_text="We supply AO-1010.\n\nBest regards,\n\n"+legacy_text,
                body_html="<p>We supply AO-1010.</p><p>Best regards,</p>"+legacy_html)
            admin.execute("DELETE FROM email_account_signatures WHERE account_id='mail_alex_lanjing'")
            proof=EOS.compute_content_hash({**row,"mailbox_account_id":None,"sales_owner_user_id":None})
            metadata=json.dumps({"step6_migrated_legacy":{"old_queue_status":"cancelled",
                "original_send_at_beijing":row["send_at_beijing"],"approved_content_hash":proof,
                "original_mail_msgid":"fixture-old-init"}})
            admin.execute("UPDATE email_outbox SET ai_metadata_json=%s WHERE id=%s",(metadata,row["id"]))
            if bad:
                admin.execute("UPDATE crm_qev_verifications SET verdict='invalid',status='failed',safe_to_send=0 WHERE email='adminbuyer@example.invalid'")
                reject(lambda:action(row,actor="usr_alex"))
                assert not admin.execute("SELECT 1 FROM email_account_signatures WHERE account_id='mail_alex_lanjing'").fetchone()
                assert not persisted(row["id"])["sender_identity_hash"]
                admin.execute("UPDATE crm_qev_verifications SET verdict='valid',status='passed',safe_to_send=1 WHERE email='adminbuyer@example.invalid'")
            else:
                assert action(row,actor="usr_alex")["ok"]
                assert EOS.approval_valid(persisted(row["id"]))
                assert admin.execute("SELECT signature_text FROM email_account_signatures WHERE account_id='mail_alex_lanjing'").fetchone()[0]==legacy_text
            counts["approval"]+=1
        row=draft("tx-tracking-repair")
        oldtime="2030-01-07 10:00"
        prior=EOS.compute_content_hash({**row,"send_at_beijing":oldtime})
        add(admin,"email_engagement_manifests",dict(email_id=row["id"],customer_id="ca",contact_id="con-good",sender_user_id=uid,rendered_hash=prior,policy_version="fixture",created_at_utc=STAMP,enabled=1),True)
        add(admin,"change_log",dict(entity="email_outbox",entity_id=row["id"],field="send_at_beijing",old_value=oldtime,new_value=row["send_at_beijing"],actor=uid,changed_at=STAMP),True)
        scoped=0
        for statement in (
            "UPDATE email_engagement_manifests SET rendered_hash='forbidden'",
            "INSERT INTO email_account_signatures(account_id) VALUES('forbidden')",
        ):
            try:
                with pool.transaction() as c:c.execute(statement)
            except psycopg.errors.InsufficientPrivilege:scoped+=1
            else:raise AssertionError("Direct ancillary write allowed")
        ticket=issue(uid,row["id"],row["content_hash"])
        with pool.transaction() as c:
            def track(token,actor,eid,new):
                return c.execute("SELECT rebind_approval_tracking(%s,%s,%s,%s,%s)",
                    (token,actor,eid,prior,new)).fetchone()[0]
            assert not track(ticket,uid,row["id"],row["content_hash"])
            assert c.execute("SELECT bind_human_approval(%s,%s,%s,%s)",(ticket,uid,row["id"],row["content_hash"])).fetchone()[0]
            assert not track(ticket,other,row["id"],row["content_hash"])
            assert not track(ticket,uid,"tx-tracking-bad",row["content_hash"])
            assert not track(ticket,uid,row["id"],"0"*64)
            assert not c.execute("SELECT initialize_approval_legacy_signature(%s,%s,%s,%s,%s,%s,%s,%s)",
                (ticket,uid,row["id"],account,"fake","fake",0,STAMP)).fetchone()[0]
            scoped+=5
        with pool.transaction() as c:
            assert not c.execute("SELECT rebind_approval_tracking(%s,%s,%s,%s,%s)",
                (ticket,uid,row["id"],prior,row["content_hash"])).fetchone()[0]
            scoped+=1
        assert admin.execute("SELECT rendered_hash FROM email_engagement_manifests WHERE email_id=%s",(row["id"],)).fetchone()[0]==prior
        counts["ancillary_write_scope"]=scoped
        ticket=issue(uid,row["id"],row["content_hash"])
        try:
            with pool.transaction() as c:
                assert c.execute("SELECT bind_human_approval(%s,%s,%s,%s)",(ticket,uid,row["id"],row["content_hash"])).fetchone()[0]
                assert c.execute("SELECT rebind_approval_tracking(%s,%s,%s,%s,%s)",(ticket,uid,row["id"],prior,row["content_hash"])).fetchone()[0]
        except psycopg.errors.CheckViolation:counts["receipt_review_scope"]+=1
        else:raise AssertionError("Tracking repair committed without approval")
        assert admin.execute("SELECT rendered_hash FROM email_engagement_manifests WHERE email_id=%s",(row["id"],)).fetchone()[0]==prior
        assert not admin.execute("SELECT 1 FROM change_log WHERE entity='email_engagement_manifests' AND entity_id=%s",(row["id"],)).fetchone()
        assert action(row)["ok"]
        assert admin.execute("SELECT count(*) FROM change_log WHERE entity='email_engagement_manifests' AND entity_id=%s AND actor=%s",(row["id"],uid)).fetchone()[0]==1
        counts["receipt_review_scope"]+=1
        assert admin.execute("SELECT rendered_hash FROM email_engagement_manifests WHERE email_id=%s",(row["id"],)).fetchone()[0]==row["content_hash"]
        counts["tracking"]+=1
        row=draft("tx-tracking-repair-rollback",to_addr="bad@example.invalid")
        prior=EOS.compute_content_hash({**row,"send_at_beijing":oldtime})
        add(admin,"email_engagement_manifests",dict(email_id=row["id"],customer_id="ca",contact_id="con-good",sender_user_id=uid,rendered_hash=prior,policy_version="fixture",created_at_utc=STAMP,enabled=1),True)
        add(admin,"change_log",dict(entity="email_outbox",entity_id=row["id"],field="send_at_beijing",old_value=oldtime,new_value=row["send_at_beijing"],actor=uid,changed_at=STAMP),True)
        reject(lambda:action(row))
        assert admin.execute("SELECT rendered_hash FROM email_engagement_manifests WHERE email_id=%s",(row["id"],)).fetchone()[0]==prior
        assert not admin.execute("SELECT 1 FROM change_log WHERE entity='email_engagement_manifests' AND entity_id=%s",(row["id"],)).fetchone()
        counts["tracking"]+=1
        row=draft("tx-tracking-bad")
        add(admin,"email_engagement_manifests",dict(email_id=row["id"],customer_id="ca",contact_id="con-good",sender_user_id=uid,rendered_hash="wrong",policy_version="fixture",created_at_utc=STAMP,enabled=1),True)
        reject(lambda:action(row));counts["tracking"]+=1
        row=draft("tx-tracking-good")
        add(admin,"email_engagement_manifests",dict(email_id=row["id"],customer_id="ca",contact_id="con-good",sender_user_id=uid,rendered_hash=row["content_hash"],policy_version="fixture",created_at_utc=STAMP,enabled=1),True)
        assert action(row)["ok"];counts["tracking"]+=1
        row=draft("tx-race")
        start=threading.Barrier(2)
        def racer():
            start.wait()
            try:action(row);return True
            except HTTPException as exc:assert exc.status_code==409;return False
        with ThreadPoolExecutor(max_workers=2) as ex:
            out=list(ex.map(lambda _:racer(),range(2)))
        assert sum(out)==1 and EOS.approval_valid(persisted(row["id"]));counts["race"]+=1
        # Evidence mutation already owns the shared fence; approval must
        # wait, then observe the committed invalidation. No stale snapshot.
        row=draft("tx-qev-race")
        from time import monotonic,sleep
        with ThreadPoolExecutor(max_workers=1) as ex:
            with admin.transaction():
                admin.execute("UPDATE crm_qev_verifications SET verdict='invalid',status='failed',safe_to_send=0 WHERE email='good@example.invalid'")
                future=ex.submit(action,row)
                # Prove actual server-side lock wait, not merely a slow caller.
                deadline=monotonic()+3
                waiting=False
                while monotonic()<deadline:
                    admin.execute("SELECT pg_stat_clear_snapshot()")
                    waiting=bool(admin.execute("SELECT 1 FROM pg_stat_activity WHERE usename='p3_approval_writer' AND wait_event_type='Lock' AND query LIKE '%lock_approval_evidence%'").fetchone())
                    if waiting:break
                    sleep(.02)
                assert waiting and not future.done(),"approval did not wait on evidence fence"
            reject(lambda:future.result(timeout=5))
        assert persisted(row["id"])["status"]=="awaiting_approval"
        admin.execute("UPDATE crm_qev_verifications SET verdict='valid',status='passed',safe_to_send=1 WHERE email='good@example.invalid'")
        counts["race"]+=1
        # Hold and approve race: a held draft cannot also become approved.
        row=draft("tx-hold-race")
        barrier=threading.Barrier(2)
        def contend(hold):
            barrier.wait()
            try:
                if hold:change_review_hold(pool,uid,row["id"],held=True)
                else:action(row)
                return True
            except HTTPException as exc:
                assert exc.status_code==409
                return False
        with ThreadPoolExecutor(max_workers=2) as ex:
            assert sum(ex.map(contend,(True,False)))==1
        current=persisted(row["id"])
        assert bool(current["review_held_at"]) != EOS.approval_valid(current)
        counts["race"]+=1
        # Force failure *after* the CAS and receipt insertion, verify atomic rollback.
        row=draft("tx-rollback",attachments_json=json.dumps([str(file)]))
        with patch.object(FILES,"verify_at_dispatch",side_effect=FILES.AttachmentReceiptError("forced post-insert failure")):
            try:action(row)
            except FILES.AttachmentReceiptError:pass
            else:raise AssertionError("Post-write failure committed")
        assert persisted(row["id"])["status"]=="awaiting_approval"
        assert not admin.execute("SELECT 1 FROM personal_email_attachment_receipts WHERE email_id=%s",(row["id"],)).fetchone()
        counts["attachment"]+=1
    assert admin.execute("SELECT count(*) FROM email_outbox WHERE id LIKE 'tx-%' AND (sent_at IS NOT NULL OR email_mcp_msgid IS NOT NULL OR smtp_message_id IS NOT NULL)").fetchone()[0]==0
    assert admin.execute("SELECT count(*) FROM personal_email_handoff_intents").fetchone()[0]==0
    print(json.dumps({"native_approval_transaction":counts,"fixture_approved":admin.execute("SELECT count(*) FROM email_outbox WHERE id LIKE 'tx-%' AND status='approved'").fetchone()[0]}),flush=True)

def lifecycle_checks(admin,writer,authorizer,reader):
    import hashlib,uuid,time,psycopg
    old,consumed,live,recent=(uuid.uuid4() for _ in range(4))
    fp=hashlib.sha256(b"retained replay fixture").hexdigest()
    with admin.transaction():
        assert not LIFECYCLE.install(admin)
        admin.execute("""INSERT INTO approval_request_authorizations
          (token,actor,email_id,expected_digest,expires_at,consumed_at)
          VALUES(%s,'fixture','old',%s,now()-interval '10 days',NULL),
          (%s,'fixture','consumed',%s,now()-interval '9 days',now()-interval '8 days'),
          (%s,'fixture','live',%s,now()+interval '1 hour',NULL),
          (%s,'fixture','recent',%s,now()-interval '1 day',NULL)""",
          (old,"a"*64,consumed,"b"*64,live,"c"*64,recent,"d"*64))
        admin.execute("INSERT INTO approval_signed_requests VALUES(%s,%s,now()-interval '10 days')",
                      (fp,int(time.time())-864000))
    checks=1
    for limit in (0,1001,True):
        with admin.transaction():
            try:LIFECYCLE.archive_expired(admin,limit=limit)
            except ValueError:checks+=1
            else:raise AssertionError("Invalid batch limit accepted")
    class Undo(Exception):pass
    for mutation in (
        "ALTER TABLE approval_ticket_archive ADD COLUMN unexpected text",
        "GRANT SELECT(token_hash) ON approval_ticket_archive TO p3_approval_writer",
        "DELETE FROM approval_schema_versions WHERE version=4",
    ):
        try:
            with admin.transaction():
                admin.execute(mutation)
                try:LIFECYCLE.archive_expired(admin)
                except RuntimeError:checks+=1
                else:raise AssertionError("Archive drift accepted")
                raise Undo()
        except Undo:pass
    try:
        with admin.transaction():
            assert LIFECYCLE.archive_expired(admin,limit=1)==1
            raise Undo()
    except Undo:pass
    assert admin.execute("SELECT count(*) FROM approval_ticket_archive").fetchone()[0]==0
    assert admin.execute("SELECT count(*) FROM approval_request_authorizations WHERE token=%s",(old,)).fetchone()[0]==1
    checks+=1
    with admin.transaction():
        assert LIFECYCLE.archive_expired(admin,limit=1)==1
    assert admin.execute("SELECT count(*) FROM approval_ticket_archive").fetchone()[0]==1
    checks+=1
    with admin.transaction():
        assert LIFECYCLE.archive_expired(admin,limit=1)==1
        assert LIFECYCLE.archive_expired(admin,limit=1)==0
    assert admin.execute("SELECT count(*) FROM approval_ticket_archive").fetchone()[0]==2
    checks+=1
    for token,was_consumed in ((old,False),(consumed,True)):
        archived=admin.execute("SELECT actor,consumed_at FROM approval_ticket_archive WHERE token_hash=%s",
                              (hashlib.sha256(str(token).encode()).hexdigest(),)).fetchone()
        assert archived[0]=="fixture" and bool(archived[1])==was_consumed
        assert not admin.execute("SELECT 1 FROM approval_request_authorizations WHERE token=%s",(token,)).fetchone()
        checks+=1
    assert admin.execute("SELECT count(*) FROM approval_request_authorizations WHERE token IN (%s,%s)",(live,recent)).fetchone()[0]==2
    checks+=1
    assert admin.execute("SELECT 1 FROM approval_signed_requests WHERE fingerprint=%s",(fp,)).fetchone()
    with authorizer.transaction() as c:
        assert c.execute("SELECT issue_session_human_approval(%s,%s,%s,%s,%s,%s)",
                         (fp,int(time.time()),"fixture","old","a"*64,1)).fetchone()[0] is None
    checks+=1
    for pool in (writer,authorizer,reader):
        try:
            with pool.transaction() as c:
                c.execute("SELECT * FROM approval_ticket_archive")
        except psycopg.errors.InsufficientPrivilege:checks+=1
        else:raise AssertionError("Archive exposed")
    print(json.dumps({"approval_lifecycle_checks":checks}),flush=True)


def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--bin",type=Path,required=True);ap.add_argument("--schema-source",type=Path);a=ap.parse_args()
    if not __debug__:ap.error("assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:
        report,pw,writer_pw,authorizer_pw,identity_pw=setup(admin,a.schema_source);schema_checks(admin)
        with admin.transaction():
            assert AUTH_SCHEMA.install(admin)
            assert not AUTH_SCHEMA.install(admin)
            assert REPLAY_SCHEMA.install(admin)
            assert not REPLAY_SCHEMA.install(admin)
            assert LIFECYCLE.install(admin)
            assert not LIFECYCLE.install(admin)
            assert WRITE_SCOPE.install(admin)
            assert not WRITE_SCOPE.install(admin)
            assert RECEIPT_SCOPE.install(admin)
            assert not RECEIPT_SCOPE.install(admin)
            assert SESSION_SCOPE.install(admin)
            assert not SESSION_SCOPE.install(admin)
        class UndoScope(Exception):pass
        scope_checks=0
        for mutation in (
            "GRANT UPDATE(rendered_hash) ON email_engagement_manifests TO p3_approval_writer",
            "GRANT INSERT(account_id) ON email_account_signatures TO p3_approval_writer",
            "ALTER FUNCTION p3_evidence.rebind_approval_tracking(uuid,text,text,text,text) SECURITY INVOKER",
        ):
            try:
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO p3_evidence,pg_catalog")
                    admin.execute(mutation)
                    try:WRITE_SCOPE.install(admin)
                    except RuntimeError:scope_checks+=1
                    else:raise AssertionError("Ancillary privilege drift accepted")
                    raise UndoScope()
            except UndoScope:pass
        print(json.dumps({"ancillary_schema_drift_checks":scope_checks}),flush=True)
        scope_checks=0
        for mutation in (
            "GRANT UPDATE(review_held_at) ON email_outbox TO p3_approval_writer",
            "GRANT INSERT(entity) ON change_log TO p3_approval_writer",
            "GRANT DELETE ON personal_email_attachment_receipts TO p3_approval_writer",
            "ALTER TABLE email_engagement_manifests DISABLE TRIGGER approval_tracking_commit",
        ):
            try:
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO p3_evidence,pg_catalog")
                    admin.execute(mutation)
                    try:RECEIPT_SCOPE.install(admin)
                    except RuntimeError:scope_checks+=1
                    else:raise AssertionError("Receipt/review privilege drift accepted")
                    raise UndoScope()
            except UndoScope:pass
        print(json.dumps({"receipt_schema_drift_checks":scope_checks}),flush=True)
        authenticate(root,a.bin)
        with tempfile.TemporaryDirectory(prefix="evidence-fixture-",dir=root) as tmp,patch.dict(os.environ,{"CRM_DB":str(Path(tmp)/"db.sqlite")}):
            with closing(db.get_conn(str(Path(tmp)/"db.sqlite"))) as s:
                db.init_db(s);Q.ensure_schema(s);INTAKE.ensure_schema(s);GENERIC.ensure_schema(s)
                fixtures(s,False);s.commit()
                with patch.object(T,"now_str",lambda:STAMP),patch.object(Q,"_now",lambda:dt.datetime.fromisoformat(STAMP)),RuntimePool(root,ROLE,pw,max_size=1) as pool:
                    archive=make_archive(Path(tmp)/"knowledge.sqlite")
                    run(s,pool,admin,archive)
                    with RuntimePool(root,"p3_approval_writer",writer_pw,max_size=3,timeout=5) as writer, RuntimePool(root,"p3_session_authorizer",authorizer_pw,max_size=3,timeout=5) as authorizer:
                        from postgres_gateway_identity import IdentityRepository
                        with RuntimePool(root,"p3_identity_reader",identity_pw,max_size=2,timeout=5) as identity_pool:
                            run_writer(admin,writer,authorizer,archive,Path(tmp),IdentityRepository(identity_pool))
                            lifecycle_checks(admin,writer,authorizer,pool)
        print(json.dumps(dict(mapped_tables=report["ordinary_tables"],production_rows=0,production_approval_writes=0)),flush=True)
if __name__=="__main__":main()
