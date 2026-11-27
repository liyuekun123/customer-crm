#!/usr/bin/env python3
"""Actual CRM service functions, full mapped PG schema, synthetic rows."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing,ExitStack
import json
import os
from pathlib import Path
import secrets
import threading
import tempfile
import time
from unittest.mock import patch
from postgres_isolated_rehearsal import cluster,PG,run_cmd
from postgres_catalog_shape import verify_shape
from postgres_runtime_pool import RuntimePool
from crm_business_repository import BusinessRepository,FIELDS
from postgres_p3_permissions import definer
import db
import multi_sales_original_api_compat as ORIGINAL
import multi_sales_company_shared_read as COMPANY
import multi_sales_formal_business as BUSINESS
from fastapi import HTTPException

SCHEMA="p3_business"
ACTORS=("p3_business_alice","p3_business_iris")
STAMP="2026-11-28 06:00:00"
SEEDS={
 "crm_users":(("id","username","display_name","role","status"),
    [(ACTORS[0],"a@example.invalid","Fixture A","sales","active"),(ACTORS[1],"b@example.invalid","Fixture B","sales","active")]),
 "customers":(("id","name","country","owner_user_id","excluded"),[
    ("CUS-TEST-A","alpha","CN",ACTORS[0],0),("CUS-TEST-B","Alpha","KR",ACTORS[1],0),("CUS-TEST-C","Ä Fixture",None,None,0)]),
 "products":(("code","category"),[("TEST-A","AO"),("TEST-B",None),("TEST-C","UV")]),
 "contacts":(("id","customer_id","name"),[("CON-0012","CUS-TEST-A","Historical fixture")]),
 "sales_opportunities":(("id","customer_id","title"),[("OPP-FIXTURE","CUS-TEST-A","Fixture opportunity")]),
 "quotes":(("id","customer_id","product_name","created_at"),[("QUO-0010","CUS-TEST-A","Historical quote",None)]),
 "tasks":(("id","customer_id","action","assigned_user_id","worker_state","is_send","status"),[
    ("TSK-0017","CUS-TEST-A","Old manual",ACTORS[0],"manual_only",0,"open"),
    ("TSK-0018","CUS-TEST-B","Private manual",ACTORS[1],"manual_only",0,"open"),
    ("TSK-0019","CUS-TEST-A","Outbound protected",ACTORS[0],"auto_ready",1,"open")]),
}

def seed(c,pg):
    for table,(cols,rows) in SEEDS.items():
        sql="INSERT INTO "+table+"("+",".join(cols)+") VALUES("+",".join(["%s" if pg else "?"]*len(cols))+")"
        with closing(c.cursor()) as cur:cur.executemany(sql,rows)

def setup(admin):
    from psycopg import sql
    report=verify_shape(admin,extended=True,schema=SCHEMA,keep=True)
    passwords={uid:secrets.token_urlsafe(32) for uid in ACTORS}
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_business,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute("REVOKE TEMPORARY ON DATABASE postgres FROM PUBLIC")
        admin.execute("SET LOCAL password_encryption='scram-sha-256'")
        for uid,password in passwords.items():
            admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Identifier(uid),sql.Literal(password)))
        admin.execute("CREATE ROLE p3_business_allocator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS")
        admin.execute("CREATE ROLE p3_business_guard NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS")
        seed(admin,True)
        admin.execute("CREATE TABLE business_id_counters(entity text PRIMARY KEY,n bigint NOT NULL CHECK(n>=0))")
        for table,high in (("contacts",12),("quotes",10),("tasks",19)):
            admin.execute("INSERT INTO business_id_counters VALUES(%s,%s)",(table,high))
        admin.execute("GRANT USAGE ON SCHEMA p3_business TO p3_business_allocator,p3_business_guard,p3_business_alice,p3_business_iris")
        admin.execute("GRANT SELECT,UPDATE ON business_id_counters TO p3_business_allocator")
        definer(admin,SCHEMA,"allocate_business_id","entity_name text","bigint","""
        DECLARE next_n bigint;
        BEGIN
          IF session_user::text NOT IN ('p3_business_alice','p3_business_iris') THEN RAISE EXCEPTION 'actor' USING ERRCODE='42501'; END IF;
          UPDATE business_id_counters SET n=n+1 WHERE entity=entity_name RETURNING n INTO next_n;
          IF NOT FOUND THEN RAISE EXCEPTION 'unknown entity' USING ERRCODE='22023'; END IF;
          RETURN next_n;
        END""","p3_business_allocator",ACTORS)
        roles=",".join(ACTORS)
        admin.execute("GRANT SELECT(id,username,display_name,role,status) ON crm_users TO "+roles)
        admin.execute("GRANT SELECT ON customers,contacts,quotes,products TO "+roles)
        admin.execute("GRANT UPDATE(notes,country,region,stop_reason,stop_note,updated_at) ON customers TO "+roles)
        admin.execute("ALTER TABLE customers ENABLE ROW LEVEL SECURITY")
        admin.execute("CREATE POLICY shared_customer ON customers FOR SELECT TO "+roles+" USING(true)")
        admin.execute("CREATE POLICY owned_customer_update ON customers FOR UPDATE TO "+roles+" USING(owner_user_id=session_user::text) WITH CHECK(owner_user_id=session_user::text)")
        for table in ("contacts","quotes","tasks"):
            admin.execute("GRANT INSERT("+",".join(sorted(FIELDS[table]))+") ON "+table+" TO "+roles)
            admin.execute("ALTER TABLE "+table+" ENABLE ROW LEVEL SECURITY")
            condition="EXISTS(SELECT 1 FROM customers c WHERE c.id="+table+".customer_id AND c.owner_user_id=session_user::text)"
            if table=="tasks":
                condition+=" AND (assigned_user_id IS NULL OR assigned_user_id=session_user::text) AND is_send=0 AND worker_state='manual_only' AND outbound_account_id IS NULL"
                admin.execute("GRANT SELECT ON tasks TO "+roles)
                admin.execute("GRANT UPDATE(status,done_at,updated_at,due_date,note) ON tasks TO "+roles)
                admin.execute("CREATE POLICY task_read ON tasks FOR SELECT TO "+roles+" USING("+condition+")")
                admin.execute("CREATE POLICY task_update ON tasks FOR UPDATE TO "+roles+" USING("+condition+") WITH CHECK("+condition+" AND status IN ('open','done'))")
                condition+=" AND assigned_user_id=session_user::text AND created_by_user_id=session_user::text AND status='open' AND kind='action'"
            else:
                admin.execute("CREATE POLICY shared_read ON "+table+" FOR SELECT TO "+roles+" USING(true)")
                if table=="quotes":
                    condition+=" AND (opportunity_id IS NULL OR EXISTS(SELECT 1 FROM sales_opportunities o WHERE o.id=quotes.opportunity_id AND o.customer_id=quotes.customer_id))"
            admin.execute("CREATE POLICY own_insert ON "+table+" FOR INSERT TO "+roles+" WITH CHECK("+condition+")")
        admin.execute("GRANT SELECT(id,customer_id) ON sales_opportunities TO "+roles)
        admin.execute("ALTER TABLE sales_opportunities ENABLE ROW LEVEL SECURITY")
        admin.execute("CREATE POLICY own_opps ON sales_opportunities FOR SELECT TO "+roles+" USING(EXISTS(SELECT 1 FROM customers c WHERE c.id=sales_opportunities.customer_id AND c.owner_user_id=session_user::text))")
        admin.execute("GRANT INSERT("+",".join(sorted(FIELDS["change_log"]))+") ON change_log TO "+roles)
        admin.execute("ALTER TABLE change_log ENABLE ROW LEVEL SECURITY")
        admin.execute("CREATE POLICY audit_actor ON change_log FOR INSERT TO "+roles+" WITH CHECK(actor=session_user::text)")
        seq=admin.execute("SELECT pg_get_serial_sequence('p3_business.change_log','id')").fetchone()[0]
        admin.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO "+roles).format(sql.Identifier(*seq.split("."))))
        admin.execute("GRANT SELECT ON lanjing_human_account_decisions TO p3_business_guard")
        admin.execute("ALTER FUNCTION p3_business.customer_guard() OWNER TO p3_business_guard")
        admin.execute("ALTER FUNCTION p3_business.customer_guard() SECURITY DEFINER")
        admin.execute("ALTER FUNCTION p3_business.customer_guard() SET search_path TO pg_catalog,p3_business,pg_temp")
        for fn in ("customer_guard","append_only","event_owner_snapshot","active_task_guard"):
            admin.execute("REVOKE ALL ON FUNCTION p3_business."+fn+"() FROM PUBLIC")
    return report,passwords

def auth(root,bin_dir):
    import psycopg
    (root/"data/pg_hba.conf").write_text("local all crm_rehearsal reject\nlocal all all scram-sha-256\n")
    run_cmd(bin_dir/"pg_ctl","-D",root/"data","reload")
    for _ in range(40):
        try:
            with closing(PG.connect(root)):pass
        except psycopg.OperationalError:return
        time.sleep(.05)
    raise AssertionError("bootstrap still accessible")

def exercise(store,uid):
    return [
        ORIGINAL.create_contact_in_tx(store,uid,"CUS-TEST-A",ORIGINAL.OriginalContactCreate(name="Buyer Fixture",email="BUYER@EXAMPLE.INVALID",role="Procurement",whatsapp="+00000",notes="合成",is_primary=1)),
        ORIGINAL.create_quote_in_tx(store,uid,"CUS-TEST-A",ORIGINAL.OriginalQuoteCreate(product_name="AO-1010",price=2.5,qty="1000 kg",opportunity_id="OPP-FIXTURE",valid_until="2026-12-20")),
        BUSINESS.add_task_in_tx(store,uid,"CUS-TEST-A",BUSINESS.TaskCreate(action="Follow up",due_date="2026-12-01",note="Fixture"))
    ]

def check_errors(store,uid):
    actions=[
      (403,lambda:ORIGINAL.create_contact_in_tx(store,uid,"CUS-TEST-B",ORIGINAL.OriginalContactCreate(name="Wrong"))),
      (422,lambda:ORIGINAL.create_contact_in_tx(store,uid,"CUS-TEST-A",ORIGINAL.OriginalContactCreate(name="Invalid",email="not-email"))),
      (422,lambda:ORIGINAL.create_quote_in_tx(store,uid,"CUS-TEST-A",ORIGINAL.OriginalQuoteCreate(product_name="AO",opportunity_id="missing"))),
      (422,lambda:BUSINESS.add_task_in_tx(store,uid,"CUS-TEST-A",BUSINESS.TaskCreate(action="Invalid",due_date="2026-99-99"))),
    ]
    for code,call in actions:
        try:call()
        except HTTPException as exc:assert exc.status_code==code
        else:raise AssertionError("business validation bypass")
    return len(actions)

def rows(c,table,cols):
    return [tuple(r) for r in c.execute("SELECT "+",".join(cols)+" FROM "+table+" ORDER BY id")]

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--bin",type=Path,required=True);args=ap.parse_args()
    if not __debug__:ap.error("assertions required")
    with cluster(args.bin) as root, closing(PG.connect(root)) as admin:
        report,passwords=setup(admin);auth(root,args.bin)
        with tempfile.TemporaryDirectory(prefix="sqlite-business-",dir=root) as tmp:
            path=Path(tmp)/"fixture.db";os.environ["CRM_DB"]=str(path)
            with closing(db.get_conn(str(path))) as s:
                db.init_db(s);seed(s,False);s.commit()
                uid=ACTORS[0]
                with ExitStack() as stack:
                    for m in (db,ORIGINAL,BUSINESS):stack.enter_context(patch.object(m,"now_str",lambda:STAMP))
                    pool=stack.enter_context(RuntimePool(root,uid,passwords[uid],max_size=3))
                    other=stack.enter_context(RuntimePool(root,ACTORS[1],passwords[ACTORS[1]],max_size=2))
                    with pool.transaction() as c:
                        pg=BusinessRepository(c,dialect="postgresql"); sq=BusinessRepository(s)
                        s.execute("BEGIN IMMEDIATE")
                        assert check_errors(sq,uid)==check_errors(pg,uid)==4
                        result_s=exercise(sq,uid);result_p=exercise(pg,uid)
                        assert result_s==result_p,(result_s,result_p)
                        tid=result_s[-1]["id"]
                        for operation in (
                          lambda store:BUSINESS.edit_customer_in_tx(store,uid,"CUS-TEST-A",BUSINESS.CustomerEdit(notes="Fixture customer notes",country="CN",region="Asia")),
                          lambda store:BUSINESS.add_contact_in_tx(store,uid,"CUS-TEST-A",BUSINESS.ContactCreate(name="Formal fixture",email="formal@example.invalid")),
                          lambda store:BUSINESS.add_quote_in_tx(store,uid,"CUS-TEST-A",BUSINESS.QuoteCreate(product_name="UV-531",price=3.25,currency="USD"))):
                            assert operation(sq)==operation(pg)
                        for store in (sq,pg):
                            assert BUSINESS.reschedule_task_in_tx(store,uid,tid,BUSINESS.TaskReschedule(due_date="2026-12-03",note="Edited"))["changed"]
                            assert BUSINESS.complete_task_in_tx(store,uid,tid)["status"]=="done"
                        s.commit()
                    with pool.transaction(read_only=True) as c:
                        pg=BusinessRepository(c,dialect="postgresql")
                        assert COMPANY.directory(s,uid)==COMPANY.directory_in_tx(pg,uid)
                        assert ORIGINAL.quotes(s,uid)==ORIGINAL.quotes_in_tx(pg,uid)
                        assert ORIGINAL.products(s,uid)==ORIGINAL.products_in_tx(pg,uid)
                        try:COMPANY.directory_in_tx(pg,ACTORS[1])
                        except HTTPException as exc:assert exc.status_code==403
                        else:raise AssertionError("actor impersonation")
                    admin.execute("SET search_path TO p3_business,pg_catalog")
                    for table,cols in (("customers",("id","name","notes","country","region")),("contacts",("id","customer_id","name","email","role","whatsapp","notes","is_primary")),
                        ("quotes",("id","customer_id","product_name","price","qty","valid_until","opportunity_id")),
                        ("tasks",("id","customer_id","action","status","due_date","note","is_send","worker_state","assigned_user_id")),
                        ("change_log",("entity","entity_id","field","old_value","new_value","actor","reason","changed_at"))):
                        assert rows(s,table,cols)==rows(admin,table,cols),table
                    n=admin.execute("SELECT count(*) FROM contacts").fetchone()[0]
                    try:
                        with pool.transaction() as c:
                            ORIGINAL.create_contact_in_tx(BusinessRepository(c,dialect="postgresql"),uid,"CUS-TEST-A",ORIGINAL.OriginalContactCreate(name="Rollback"))
                            raise ValueError("rollback")
                    except ValueError:pass
                    assert admin.execute("SELECT count(*) FROM contacts").fetchone()[0]==n
                    def add(i):
                        actor,p,cid=(uid,pool,"CUS-TEST-A") if i%2==0 else (ACTORS[1],other,"CUS-TEST-B")
                        with p.transaction() as c:
                            return ORIGINAL.create_contact_in_tx(BusinessRepository(c,dialect="postgresql"),actor,cid,ORIGINAL.OriginalContactCreate(name="Concurrent "+str(i)))["id"]
                    with ThreadPoolExecutor(max_workers=4) as ex:ids=list(ex.map(add,range(12)))
                    assert len(set(ids))==12 and sorted(ids)==[f"CON-{i:04d}" for i in range(15,27)]
                    with other.transaction(read_only=True) as c:
                        assert c.execute("SELECT count(*) FROM tasks WHERE customer_id='CUS-TEST-A'").fetchone()[0]==0
                    import psycopg
                    denials=0
                    for stmt in ("INSERT INTO contacts(id,customer_id,name) VALUES('forged','CUS-TEST-B','Wrong')",
                        "UPDATE tasks SET status='done' WHERE id='TSK-0019'",
                        "UPDATE business_id_counters SET n=0",
                        "SELECT credential_ref FROM crm_users","SELECT * FROM email_outbox"):
                        try:
                            with pool.transaction() as c:
                                cursor=c.execute(stmt)
                                if stmt.startswith("UPDATE tasks"):assert cursor.rowcount==0;denials+=1
                                else:raise AssertionError("access bypass")
                        except psycopg.errors.InsufficientPrivilege:denials+=1
                    assert denials==5
                    # Hold an actual service transaction while an admin
                    # transfer competes for the parent lock. The transfer
                    # must wait, then former employee loses write authority.
                    admin.execute("INSERT INTO customers(id,name,owner_user_id) VALUES('CUS-RACE','Ownership fixture',%s)",(uid,))
                    ready=threading.Event()
                    def transfer():
                        with admin.transaction():
                            ready.set()
                            admin.execute("UPDATE customers SET owner_user_id=%s WHERE id='CUS-RACE'",(ACTORS[1],))
                    with ThreadPoolExecutor(max_workers=1) as ex:
                        with pool.transaction() as c:
                            ORIGINAL.create_contact_in_tx(BusinessRepository(c,dialect="postgresql"),uid,"CUS-RACE",ORIGINAL.OriginalContactCreate(name="Before transfer"))
                            waiting=ex.submit(transfer)
                            assert ready.wait(3)
                            time.sleep(.1)
                            assert not waiting.done()
                        waiting.result(timeout=5)
                    with pool.transaction() as c:
                        try:ORIGINAL.create_contact_in_tx(BusinessRepository(c,dialect="postgresql"),uid,"CUS-RACE",ORIGINAL.OriginalContactCreate(name="After transfer"))
                        except HTTPException as exc:assert exc.status_code==403
                        else:raise AssertionError("former owner can write")
                    with other.transaction() as c:
                        ORIGINAL.create_contact_in_tx(BusinessRepository(c,dialect="postgresql"),ACTORS[1],"CUS-RACE",ORIGINAL.OriginalContactCreate(name="New owner"))
                    print(json.dumps({"mapped_tables":report["ordinary_tables"],"actual_service_writes":8,"actual_service_reads":3,
                        "business_rejections":4,"actor_impersonation_rejected":True,"same_response_and_audit":True,
                        "cross_owner_db_denials":denials,"rollback":True,"concurrent_display_ids":len(ids),
                        "ownership_transfer_serialized":True,"production_rows_loaded":0},ensure_ascii=False),flush=True)

if __name__=="__main__":main()
