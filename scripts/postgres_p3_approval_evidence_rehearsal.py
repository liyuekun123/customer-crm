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
from approval_evidence_repository import EvidenceRepository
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
        if name=="risk":
            row.update(source="Agent官网研究: fixture",notes="页面摘录：risk@example.invalid")
        if name=="card":
            row.update(source="Customer Intake business card: fixture")
        add(c,"contacts",row,pg)
    for name,verdict,safe,accept,disposable in (("good","valid",1,0,0),("bad","invalid",0,0,0),("uncertain","unknown",0,0,0),("risk","valid",0,1,0),("unproven","valid",0,1,0),("card","valid",0,1,0),("cool","valid",1,0,0),("oldcool","valid",1,0,0)):
        add(c,"crm_qev_verifications",dict(email=name+"@example.invalid",status="passed" if verdict=="valid" else "blocked",verdict=verdict,safe_to_send=safe,accept_all=accept,role_email=0,disposable=disposable,checked_at=AT,updated_at=AT),pg)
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
            verdict=verdict,safe_to_send=0,accept_all=1,role_email=0,disposable=0,checked_at=AT,updated_at=AT),pg)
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
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_evidence,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute("SET LOCAL password_encryption='scram-sha-256'")
        admin.execute(sql.SQL("CREATE ROLE p3_evidence_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(pw)))
        fixtures(admin,True)
        admin.execute("GRANT USAGE ON SCHEMA p3_evidence TO p3_evidence_reader")
        # Trusted internal-only cross-mailbox read scope. No account credentials,
        # audit history mutation, outbox mutation or sending privileges.
        admin.execute("GRANT SELECT ON crm_qev_verifications,email_outbox,email_inbound,contacts,email_bounces,email_temporary_delivery_failures TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id) ON crm_qev_api_audit TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id,country,tz,excluded,merged_into) ON customers TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id,customer_id,task_type,trigger_type,source_event_id,note) ON tasks TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id,customer_id,contact_id,direction,channel,source,message_id) ON events TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id,entity,entity_id,field,actor,reason,old_value,new_value,changed_at,evidence_json) ON change_log TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id,customer_id,source,status,created_at,notes) ON crm_customer_intake TO p3_evidence_reader")
        admin.execute("GRANT SELECT(outbox_id,stage) ON crm_intake_trial_jobs TO p3_evidence_reader")
        admin.execute("GRANT SELECT(email_id,state,reason) ON lanjing_generic_draft_reviews TO p3_evidence_reader")
        admin.execute("GRANT SELECT(id,address_normalized,company_id,channel,verification_status,enabled) ON channel_accounts TO p3_evidence_reader")
    return report,pw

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

def run(s,pool,admin):
    counts=dict(qev=0,thread=0,hours=0,form=0,resume=0,card=0,purpose=0,negative=0)
    with pool.transaction(read_only=True) as p:
        store=EvidenceRepository(p,dialect="postgresql")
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
        for name in ("cool","oldcool"):
            for at in (STAMP,"2026-12-10 06:00:00"):
                assert T.cooldown(s,name+"@example.invalid",at)==T.cooldown(p,name+"@example.invalid",at,repository=store)
                counts["qev"]+=1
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
    print(json.dumps(counts),flush=True)

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--bin",type=Path,required=True);ap.add_argument("--schema-source",type=Path);a=ap.parse_args()
    if not __debug__:ap.error("assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:
        report,pw=setup(admin,a.schema_source);authenticate(root,a.bin)
        with tempfile.TemporaryDirectory(prefix="evidence-fixture-",dir=root) as tmp,patch.dict(os.environ,{"CRM_DB":str(Path(tmp)/"db.sqlite")}):
            with closing(db.get_conn(str(Path(tmp)/"db.sqlite"))) as s:
                db.init_db(s);Q.ensure_schema(s);INTAKE.ensure_schema(s);GENERIC.ensure_schema(s)
                fixtures(s,False);s.commit()
                with patch.object(T,"now_str",lambda:STAMP),patch.object(Q,"_now",lambda:dt.datetime.fromisoformat(STAMP)),RuntimePool(root,ROLE,pw,max_size=1) as pool:
                    run(s,pool,admin)
        print(json.dumps(dict(mapped_tables=report["ordinary_tables"],production_rows=0,approval_writes=0)),flush=True)
if __name__=="__main__":main()
