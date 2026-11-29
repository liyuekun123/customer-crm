#!/usr/bin/env python3
"""Real manual draft function and frozen mailbox identity; isolated synthetic only."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json, os, secrets, tempfile, threading
from pathlib import Path
from unittest.mock import patch
from fastapi import HTTPException
from postgres_isolated_rehearsal import cluster,PG
from postgres_catalog_shape import verify_shape
from postgres_p3_permissions import definer
from postgres_p3_approval_rehearsal import authenticate
from postgres_runtime_pool import RuntimePool
from manual_draft_repository import ManualDraftRepository,FIELDS
from approval_draft_persistence import APPROVE
import multi_sales_draft_create_m688 as D
import multi_sales_mailbox as M
import multi_sales_original_draft_m632 as R
import multi_sales_personal_immediate_m700 as IM
import multi_sales_personal_handoff_m645 as H
import email_outbox_service as E
import db
SCHEMA="p3_manual"
USERS=("usr_p3_manual_a","usr_p3_manual_b")
STAMP="2026-11-28 06:00:00"
SEEDS={
 "crm_users":(("id","username","display_name","role","status"),[(u,chr(97+i)+"@example.invalid","Fixture "+str(i),"sales","active") for i,u in enumerate(USERS)]),
 "customers":(("id","name","owner_user_id"),[("ca","Fixture A",USERS[0]),("cb","Fixture B",USERS[1])]),
 "contacts":(("id","customer_id","name","email","is_do_not_send"),[
 ("con-a","ca","Fixture","buyer-a@example.invalid",0),("con-b","cb","Fixture","buyer-b@example.invalid",0),
 ("con-race","ca","Fixture","race@example.invalid",0),("con-old","ca","Fixture","old@example.invalid",0),
 ("con-block","ca","Fixture","blocked@example.invalid",1)]),
 "channel_accounts":(("id","company_id","channel","address_normalized","verification_status","enabled"),
 [(f"mail-{i}","LANJING","email",chr(97+i)+"@example.invalid","verified",1) for i,u in enumerate(USERS)]),
 "user_channel_bindings":(("user_id","account_id","permission","active"),[(u,f"mail-{i}","owner",1) for i,u in enumerate(USERS)]),
 "mailbox_transport_profiles":(("mailbox_account_id","transport_key","status"),[(f"mail-{i}","http://127.0.0.1:4193","ready") for i in range(2)]),
 "email_account_signatures":(("account_id","signature_text","signature_html","version","show_logo","updated_at"),
 [(f"mail-{i}",f"Fixture {i}",f"<div>Fixture {i}</div>",1,0,STAMP) for i in range(2)]),
 "email_outbox":(("id","customer_id","contact_id","sales_owner_user_id","mailbox_account_id","status","approval_status"),
 [("EML-0010","ca","con-old",USERS[1],"mail-1","draft","awaiting_approval")]),
}
def seed(c,pg):
    for t,(cols,rows) in SEEDS.items():
        with closing(c.cursor()) as cur:cur.executemany("INSERT INTO "+t+"("+",".join(cols)+") VALUES("+",".join(["%s" if pg else "?"]*len(cols))+")",rows)
def setup(admin,source=None):
    from psycopg import sql
    report=verify_shape(admin,extended=True,schema=SCHEMA,keep=True,source_path=source)
    passwords={u:secrets.token_urlsafe(32) for u in USERS}
    roles=",".join(USERS)
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_manual,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute("SET LOCAL password_encryption='scram-sha-256'")
        for u,pw in passwords.items():
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Identifier(u),sql.Literal(pw)))
        admin.execute("CREATE ROLE p3_manual_guard NOLOGIN NOSUPERUSER NOBYPASSRLS")
        seed(admin,True)
        admin.execute("CREATE TABLE manual_runtime(id integer PRIMARY KEY CHECK(id=1),n bigint NOT NULL)")
        admin.execute("INSERT INTO manual_runtime VALUES(1,10)")
        admin.execute("GRANT USAGE ON SCHEMA p3_manual TO "+roles+",p3_manual_guard")
        admin.execute("GRANT SELECT,UPDATE ON manual_runtime TO p3_manual_guard")
        definer(admin,SCHEMA,"lock_manual_draft_runtime","","void","""BEGIN
         PERFORM 1 FROM manual_runtime WHERE id=1 FOR UPDATE;
         IF NOT FOUND THEN RAISE EXCEPTION 'missing lock'; END IF;
        END""","p3_manual_guard",USERS)
        definer(admin,SCHEMA,"serialize_manual","","trigger","BEGIN PERFORM lock_manual_draft_runtime(); RETURN NULL; END","p3_manual_guard",())
        from postgres_display_ids import install
        install(admin,SCHEMA,owner="p3_manual_guard",grantees={role:('email_outbox',) for role in USERS})
        for table in ("crm_users","customers","contacts","tasks","channel_accounts","user_channel_bindings","mailbox_transport_profiles","email_account_signatures","email_outbox"):
            admin.execute("CREATE TRIGGER manual_lock BEFORE INSERT OR UPDATE OR DELETE ON "+table+" FOR EACH STATEMENT EXECUTE FUNCTION serialize_manual()")
        admin.execute("GRANT SELECT(id,username,display_name,role,status) ON crm_users TO "+roles)
        admin.execute("GRANT SELECT(id,owner_user_id,excluded,merged_into) ON customers TO "+roles+",p3_manual_guard")
        admin.execute("GRANT SELECT(id,customer_id,email,is_do_not_send) ON contacts TO "+roles)
        admin.execute("GRANT SELECT(id,customer_id,assigned_user_id,status,is_send,worker_state,outbound_account_id) ON tasks TO "+roles)
        admin.execute("GRANT SELECT ON channel_accounts,user_channel_bindings,crm_user_preferences,email_account_signatures TO "+roles)
        admin.execute("GRANT SELECT(mailbox_account_id,transport_key,status) ON mailbox_transport_profiles TO "+roles)
        for table,cond in (
            ("crm_users","id=session_user::text"),
            ("user_channel_bindings","user_id=session_user::text"),
            ("crm_user_preferences","user_id=session_user::text"),
            ("channel_accounts","EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.account_id=channel_accounts.id AND b.user_id=session_user::text AND b.active=1)"),
            ("mailbox_transport_profiles","EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.account_id=mailbox_transport_profiles.mailbox_account_id AND b.user_id=session_user::text AND b.active=1)"),
            ("email_account_signatures","EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.account_id=email_account_signatures.account_id AND b.user_id=session_user::text AND b.active=1)"),
            ("tasks","EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id AND c.owner_user_id=session_user::text)")):
            admin.execute("ALTER TABLE "+table+" ENABLE ROW LEVEL SECURITY")
            admin.execute("CREATE POLICY own_read ON "+table+" FOR SELECT TO "+roles+" USING("+cond+")")
        admin.execute("GRANT SELECT ON email_outbox TO "+roles)
        admin.execute("GRANT SELECT(customer_id,contact_id,status) ON email_outbox TO p3_manual_guard")
        admin.execute("GRANT INSERT("+",".join(FIELDS)+") ON email_outbox TO "+roles)
        admin.execute("ALTER TABLE email_outbox ENABLE ROW LEVEL SECURITY")
        admin.execute("CREATE POLICY mine ON email_outbox FOR SELECT TO "+roles+" USING(sales_owner_user_id=session_user::text AND EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.account_id=email_outbox.mailbox_account_id AND b.active=1 AND b.permission='owner'))")
        admin.execute("CREATE POLICY guard_busy ON email_outbox FOR SELECT TO p3_manual_guard USING(true)")
        admin.execute("CREATE POLICY draft_only ON email_outbox FOR INSERT TO "+roles+""" WITH CHECK(
         sales_owner_user_id=session_user::text AND created_by_user_id=session_user::text
         AND status='awaiting_approval' AND approval_status='awaiting_approval'
         AND EXISTS(SELECT 1 FROM customers c WHERE c.id=email_outbox.customer_id AND c.owner_user_id=session_user::text AND c.excluded=0 AND coalesce(c.merged_into,'')='')
         AND EXISTS(SELECT 1 FROM user_channel_bindings b WHERE b.account_id=email_outbox.mailbox_account_id AND b.active=1 AND b.permission='owner')
         AND EXISTS(SELECT 1 FROM contacts c WHERE c.id=email_outbox.contact_id AND c.customer_id=email_outbox.customer_id AND c.is_do_not_send=0 AND lower(c.email)=email_outbox.to_addr))""")
        definer(admin,SCHEMA,"manual_contact_busy","cid text, contact text","boolean","""BEGIN
         IF NOT EXISTS(SELECT 1 FROM customers c WHERE c.id=cid AND c.owner_user_id=session_user::text) THEN
          RAISE EXCEPTION 'wrong owner' USING ERRCODE='42501'; END IF;
         RETURN EXISTS(SELECT 1 FROM email_outbox e WHERE e.customer_id=cid AND e.contact_id=contact
          AND e.status IN ('draft','awaiting_approval','approved','scheduled','sending','failed','delivery_unconfirmed'));
        END""","p3_manual_guard",USERS)
        admin.execute("GRANT INSERT(entity,entity_id,field,old_value,new_value,actor,reason,changed_at,evidence_json) ON change_log TO "+roles)
        seq=admin.execute("SELECT pg_get_serial_sequence('p3_manual.change_log','id')").fetchone()[0]
        admin.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO "+roles).format(sql.Identifier(*seq.split("."))))
        admin.execute("GRANT SELECT,INSERT,DELETE ON active_task_reservations TO p3_manual_guard")
        admin.execute("ALTER FUNCTION active_task_guard() OWNER TO p3_manual_guard")
        admin.execute("ALTER FUNCTION active_task_guard() SECURITY DEFINER")
        admin.execute("ALTER FUNCTION active_task_guard() SET search_path TO pg_catalog,p3_manual,pg_temp")
        admin.execute("REVOKE ALL ON FUNCTION active_task_guard() FROM PUBLIC")
        # The production catalogue currently lacks the optional immediate
        # intent table. Use its exact application DDL in the isolated schema
        # only; do not silently treat a missing PG table as no handoff.
        admin.execute(IM.SCHEMA)
        for table in ("personal_email_handoff_intents","personal_email_immediate_intents"):
            admin.execute("CREATE TRIGGER manual_lock BEFORE INSERT OR UPDATE OR DELETE ON "+table+" FOR EACH STATEMENT EXECUTE FUNCTION serialize_manual()")
            admin.execute("GRANT SELECT(email_id) ON "+table+" TO p3_manual_guard")
        admin.execute("GRANT SELECT ON email_outbox TO p3_manual_guard")
        admin.execute("GRANT UPDATE(status,approval_status,approved_content_hash,approved_at,approved_by,approved_by_user_id,updated_at) ON email_outbox TO p3_manual_guard")
        admin.execute("CREATE POLICY guard_revoke ON email_outbox FOR UPDATE TO p3_manual_guard USING(true) WITH CHECK(status='awaiting_approval' AND approval_status='awaiting_approval' AND approved_content_hash IS NULL AND approved_at IS NULL AND approved_by IS NULL AND approved_by_user_id IS NULL)")
        for table,columns in (("crm_users","id,username,role,status"),("user_channel_bindings","user_id,account_id,active,permission"),("channel_accounts","id,company_id,channel,address_normalized")):
            admin.execute("GRANT SELECT("+columns+") ON "+table+" TO p3_manual_guard")
            admin.execute("CREATE POLICY guard_read ON "+table+" FOR SELECT TO p3_manual_guard USING(true)")
        admin.execute("GRANT INSERT(entity,entity_id,field,old_value,new_value,actor,reason,changed_at) ON change_log TO p3_manual_guard")
        admin.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO p3_manual_guard").format(sql.Identifier(*seq.split("."))))
        definer(admin,SCHEMA,"manual_handoff_exists","eid text","boolean","""BEGIN
         IF NOT EXISTS(SELECT 1 FROM email_outbox e JOIN customers c ON c.id=e.customer_id
            WHERE e.id=eid AND e.sales_owner_user_id=session_user::text AND c.owner_user_id=session_user::text) THEN
            RAISE EXCEPTION 'wrong owner' USING ERRCODE='42501'; END IF;
         RETURN EXISTS(SELECT 1 FROM personal_email_handoff_intents h WHERE h.email_id=eid)
           OR EXISTS(SELECT 1 FROM personal_email_immediate_intents i WHERE i.email_id=eid);
        END""","p3_manual_guard",USERS)
        definer(admin,SCHEMA,"revoke_manual_approval","eid text, stamp text, why text","boolean","""
        DECLARE prev email_outbox%ROWTYPE; field_name text; old_value_text text; new_value_text text;
        BEGIN
         PERFORM lock_manual_draft_runtime();
         SELECT e.* INTO prev FROM email_outbox e
          JOIN customers c ON c.id=e.customer_id
          JOIN crm_users u ON u.id=e.sales_owner_user_id
          JOIN user_channel_bindings b ON b.user_id=u.id AND b.account_id=e.mailbox_account_id
          JOIN channel_accounts a ON a.id=b.account_id
          WHERE e.id=eid AND e.sales_owner_user_id=session_user::text AND c.owner_user_id=session_user::text
          AND u.status='active' AND u.role='sales' AND b.active=1 AND b.permission='owner'
          AND a.company_id='LANJING' AND a.channel='email' AND lower(trim(u.username))=lower(trim(a.address_normalized));
         IF NOT FOUND THEN RAISE EXCEPTION 'wrong owner' USING ERRCODE='42501'; END IF;
         IF manual_handoff_exists(eid) OR prev.status NOT IN ('draft','awaiting_approval','approved')
          OR (prev.approved_content_hash IS NULL AND prev.approval_status<>'approved') THEN RETURN false; END IF;
         UPDATE email_outbox SET status='awaiting_approval',approval_status='awaiting_approval',
          approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,approved_by_user_id=NULL,updated_at=stamp
          WHERE id=eid AND sales_owner_user_id=session_user::text;
         IF NOT FOUND THEN RETURN false; END IF;
         FOREACH field_name IN ARRAY ARRAY['status','approval_status','approved_content_hash','approved_at','approved_by','approved_by_user_id','updated_at'] LOOP
           old_value_text:=to_jsonb(prev)->>field_name;
           new_value_text:=CASE WHEN field_name IN ('status','approval_status') THEN 'awaiting_approval'
                           WHEN field_name='updated_at' THEN stamp ELSE NULL END;
           IF coalesce(old_value_text,'')<>coalesce(new_value_text,'') THEN
              INSERT INTO change_log(entity,entity_id,field,old_value,new_value,actor,reason,changed_at)
               VALUES('email_outbox',eid,field_name,old_value_text,new_value_text,session_user::text,why,stamp);
           END IF;
         END LOOP;
         RETURN true;
        END""","p3_manual_guard",USERS)
    return report,passwords

def payload(contact="con-a",to="buyer-a@example.invalid",**kw):
    return D.NewDraft(contact_id=contact,to_addr=to,subject="Synthetic manual draft",body_text="Hello fixture.",**kw)
def create(c,uid,cid,p,pg=False):
    return D.create_in_tx(ManualDraftRepository(c,dialect="postgresql" if pg else "sqlite"),uid,cid,p)
def deny(call,code):
    try:call()
    except HTTPException as e:assert e.status_code==code,(e.status_code,e.detail,code)
    else:raise AssertionError("unexpected authorization")

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--bin",type=Path,required=True);ap.add_argument('--schema-source',type=Path);a=ap.parse_args()
    if not __debug__:ap.error("assertions required")
    with cluster(a.bin) as root,closing(PG.connect(root)) as admin:
        report,passwords=setup(admin,a.schema_source);authenticate(root,a.bin)
        with tempfile.TemporaryDirectory(prefix="manual-fixture-",dir=root) as tmp,patch.dict(os.environ,{"CRM_DB":str(Path(tmp)/"db.sqlite"),"CRM_EMAIL_ENGAGEMENT_MODE":"off"}):
            with closing(db.get_conn(str(Path(tmp)/"db.sqlite"))) as s:
                db.init_db(s);s.execute(H.SCHEMA);s.execute(IM.SCHEMA);seed(s,False);s.commit()
                with patch.object(D,"now_str",lambda:STAMP),RuntimePool(root,USERS[0],passwords[USERS[0]],max_size=4) as pool,RuntimePool(root,USERS[1],passwords[USERS[1]],max_size=2) as other:
                    uid=USERS[0]
                    with pool.transaction() as p:
                        s.execute("BEGIN IMMEDIATE")
                        result=create(s,uid,"ca",payload())
                        actual=create(p,uid,"ca",payload(),True)
                        assert actual==result,(actual,result)
                        s.commit()
                    eid=result["id"]
                    cols=",".join(FIELDS)
                    r=s.execute("SELECT "+cols+" FROM email_outbox WHERE id=?",(eid,)).fetchone()
                    pr=admin.execute("SELECT "+cols+" FROM p3_manual.email_outbox WHERE id=%s",(eid,)).fetchone()
                    assert tuple(r)==tuple(pr)
                    assert E.compute_content_hash(dict(pr))==actual["content_hash"]
                    audit="SELECT entity,entity_id,field,old_value,new_value,actor,reason,changed_at,evidence_json FROM "
                    assert tuple(s.execute(audit+"change_log WHERE entity_id=?",(eid,)).fetchone())==tuple(admin.execute(audit+"p3_manual.change_log WHERE entity_id=%s",(eid,)).fetchone())
                    with pool.transaction(read_only=True) as p:
                        store=ManualDraftRepository(p,dialect="postgresql")
                        assert M.validate_outbox_account(s,dict(r))["id"]==M.validate_outbox_account(p,dict(pr),repository=store)["id"]
                        assert M.signature_snapshot(s,"mail-0")==M.signature_snapshot(p,"mail-0",repository=store)
                        assert not store.signature("mail-1")
                        assert p.execute("SELECT count(*) FROM email_outbox WHERE id='EML-0010'").fetchone()[0]==0
                    with other.transaction(read_only=True) as p:
                        assert p.execute("SELECT count(*) FROM email_outbox WHERE id=%s",(eid,)).fetchone()[0]==0
                    for cid,pay,code in (("cb",payload("con-b","buyer-b@example.invalid"),403),
                      ("ca",payload("con-a","wrong@example.invalid"),409),("ca",payload(),409),
                      ("ca",payload("con-block","blocked@example.invalid"),409),
                      ("ca",payload("con-old","old@example.invalid"),409)):
                        s.execute("BEGIN IMMEDIATE")
                        deny(lambda:create(s,uid,cid,pay),code);s.rollback()
                        with pool.transaction() as p:deny(lambda:create(p,uid,cid,pay,True),code)
                    with pool.transaction() as p:
                        deny(lambda:create(p,USERS[1],"cb",payload("con-b","buyer-b@example.invalid"),True),403)
                        deny(lambda:create(p,uid,"ca",payload("con-race","race@example.invalid",attachments=["fictional"]),True),409)
                    barrier=threading.Barrier(2,timeout=5)
                    def race(_):
                        try:
                            with pool.transaction() as p:
                                barrier.wait()
                                create(p,uid,"ca",payload("con-race","race@example.invalid"),True)
                            return 1
                        except HTTPException as e:assert e.status_code==409;return 0
                    with ThreadPoolExecutor(max_workers=2) as ex:assert sum(ex.map(race,range(2)))==1
                    admin.execute("UPDATE p3_manual.email_account_signatures SET version=2 WHERE account_id='mail-0'")
                    with pool.transaction(read_only=True) as p:
                        try:M.validate_outbox_account(p,dict(pr),repository=ManualDraftRepository(p,dialect="postgresql"))
                        except M.MailboxIdentityError as e:assert "signature changed" in str(e)
                        else:raise AssertionError("stale signature accepted")
                    import psycopg
                    for sql,args in (APPROVE.bind(dict(stamp=STAMP,uid=uid,digest=actual["content_hash"],eid=eid,account="mail-0"),dialect="postgresql"),
                        ("UPDATE manual_runtime SET n=0",()),("UPDATE display_id_counters SET n=0",()),("SELECT credential_ref FROM mailbox_transport_profiles",())):
                        try:
                            with pool.transaction() as p:p.execute(sql,args)
                        except psycopg.errors.InsufficientPrivilege:pass
                        else:raise AssertionError("privilege bypass")
                    # Seed an already-approved row solely to test the real
                    # revocation workflow. PG positive approval is still denied.
                    approved_cols=("status='approved',approval_status='approved',approved_content_hash=content_hash,"
                        "approved_at='2026-11-28 05:59:00',approved_by_user_id=sales_owner_user_id,approved_by=sales_owner_user_id")
                    s.execute("UPDATE email_outbox SET "+approved_cols+" WHERE id=?",(eid,));s.commit()
                    admin.execute("UPDATE p3_manual.email_outbox SET "+approved_cols+" WHERE id=%s",(eid,))
                    # A committed handoff blocks revocation on both engines.
                    cols="email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,send_at_beijing,state,created_at,changed_at"
                    vals=(eid,uid,"mail-0",actual["content_hash"],"2026-12-01 10:00:00","prepared",STAMP,STAMP)
                    s.execute("INSERT INTO personal_email_handoff_intents("+cols+") VALUES(?,?,?,?,?,?,?,?)",vals);s.commit()
                    admin.execute("INSERT INTO p3_manual.personal_email_handoff_intents("+cols+") VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",vals)
                    with patch.object(R,"now_str",lambda:STAMP),patch.object(db,"now_str",lambda:STAMP):
                        s.execute("BEGIN IMMEDIATE")
                        deny(lambda:R.revoke_in_tx(ManualDraftRepository(s),uid,eid,R.RevokeIn()),409);s.rollback()
                        with pool.transaction() as p:
                            deny(lambda:R.revoke_in_tx(ManualDraftRepository(p,dialect="postgresql"),uid,eid,R.RevokeIn()),409)
                            assert not p.execute("SELECT revoke_manual_approval(%s,%s,%s)",(eid,STAMP,"direct attempt")).fetchone()[0]
                        s.execute("DELETE FROM personal_email_handoff_intents WHERE email_id=?",(eid,));s.commit()
                        admin.execute("DELETE FROM p3_manual.personal_email_handoff_intents WHERE email_id=%s",(eid,))
                        # Immediate transport intent is equally immutable.
                        cols="email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,state,created_at,changed_at"
                        vals=(eid,uid,"mail-0",actual["content_hash"],"in_flight",STAMP,STAMP)
                        s.execute("INSERT INTO personal_email_immediate_intents("+cols+") VALUES(?,?,?,?,?,?,?)",vals);s.commit()
                        admin.execute("INSERT INTO p3_manual.personal_email_immediate_intents("+cols+") VALUES(%s,%s,%s,%s,%s,%s,%s)",vals)
                        s.execute("BEGIN IMMEDIATE")
                        deny(lambda:R.revoke_in_tx(ManualDraftRepository(s),uid,eid,R.RevokeIn()),409);s.rollback()
                        with pool.transaction() as p:
                            deny(lambda:R.revoke_in_tx(ManualDraftRepository(p,dialect="postgresql"),uid,eid,R.RevokeIn()),409)
                            assert not p.execute("SELECT revoke_manual_approval(%s,%s,%s)",(eid,STAMP,"direct attempt")).fetchone()[0]
                        s.execute("DELETE FROM personal_email_immediate_intents WHERE email_id=?",(eid,));s.commit()
                        admin.execute("DELETE FROM p3_manual.personal_email_immediate_intents WHERE email_id=%s",(eid,))
                        with other.transaction() as p:
                            deny(lambda:R.revoke_in_tx(ManualDraftRepository(p,dialect="postgresql"),USERS[1],eid,R.RevokeIn()),404)
                        try:
                            with other.transaction() as p:
                                p.execute("SELECT revoke_manual_approval(%s,%s,%s)",(eid,STAMP,"foreign actor"))
                        except psycopg.errors.InsufficientPrivilege:pass
                        else:raise AssertionError("foreign revoke")
                        audit_count=admin.execute("SELECT count(*) FROM p3_manual.change_log WHERE entity_id=%s",(eid,)).fetchone()[0]
                        try:
                            with pool.transaction() as p:
                                assert R.revoke_in_tx(ManualDraftRepository(p,dialect="postgresql"),uid,eid,R.RevokeIn())["changed"]==1
                                raise ValueError("rollback fixture")
                        except ValueError:pass
                        assert admin.execute("SELECT status FROM p3_manual.email_outbox WHERE id=%s",(eid,)).fetchone()[0]=="approved"
                        assert admin.execute("SELECT count(*) FROM p3_manual.change_log WHERE entity_id=%s",(eid,)).fetchone()[0]==audit_count
                        with pool.transaction() as p:
                            s.execute("BEGIN IMMEDIATE")
                            assert R.revoke_in_tx(ManualDraftRepository(s),uid,eid,R.RevokeIn())==R.revoke_in_tx(ManualDraftRepository(p,dialect="postgresql"),uid,eid,R.RevokeIn())=={"ok":True,"changed":1,"email_sent":False}
                            s.commit()
                        with pool.transaction() as p:
                            assert R.revoke_in_tx(ManualDraftRepository(p,dialect="postgresql"),uid,eid,R.RevokeIn())["changed"]==0
                    audit_cols="entity,entity_id,field,old_value,new_value,actor,reason,changed_at,evidence_json"
                    assert [tuple(x) for x in s.execute("SELECT "+audit_cols+" FROM change_log WHERE entity_id=? ORDER BY id",(eid,))]==[tuple(x) for x in admin.execute("SELECT "+audit_cols+" FROM p3_manual.change_log WHERE entity_id=%s ORDER BY id",(eid,))]
                    statecols="status,approval_status,approved_content_hash,approved_at,approved_by,approved_by_user_id,content_hash,updated_at"
                    assert tuple(s.execute("SELECT "+statecols+" FROM email_outbox WHERE id=?",(eid,)).fetchone())==tuple(admin.execute("SELECT "+statecols+" FROM p3_manual.email_outbox WHERE id=%s",(eid,)).fetchone())
                    print(json.dumps(dict(mapped_tables=report["ordinary_tables"],manual_response_and_row_equal=True,audit_equal=True,
                      owner_and_recipient_denials=5,actor_impersonation_denied=True,attachment_unported_denied=True,
                      cross_owner_duplicate_denied=True,private_mailbox_read=True,duplicate_race_winners=1,signature_staleness_denied=True,
                      approval_and_internal_write_denials=3,actual_revoke_and_audit_equal=True,handoff_revoke_denied=True,immediate_revoke_denied=True,foreign_revoke_denied=True,revoke_rollback=True,idempotent_revoke=True,production_rows=0)),flush=True)
if __name__=="__main__":main()
