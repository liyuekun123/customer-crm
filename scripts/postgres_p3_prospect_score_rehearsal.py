"""Operational V2.1 scores: same synthetic evidence on both actual engines."""
import argparse
from contextlib import closing
import os
from datetime import date,timedelta
import json
from pathlib import Path
import secrets
from unittest.mock import patch

from postgres_isolated_rehearsal import cluster,PG
from postgres_catalog_shape import verify_shape,source_catalog
from postgres_runtime_pool import RuntimePool
from postgres_prospect_score import PrivateProspectScore
import prospect_score_service as S
import db

ROLE="p3_prospect_score"


def fixtures(c,marker):
    def add(table,**fields):
        c.execute("INSERT INTO "+table+"("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(fields.values()))
    c.execute("DELETE FROM discovery_products")
    add("discovery_products",product_code="AO-1010",category="Antioxidants",exact_keywords_json='["AO-1010"]',
        generic_keywords_json='["antioxidant"]',is_active=1)
    add("discovery_products",product_code="UV-INACTIVE",category="UV",exact_keywords_json='["UV-INACTIVE"]',is_active=0)
    for name,fit,country in (("valid","target_buyer","confirmed"),("unverified","target_buyer","confirmed"),
        ("wrong-buyer","target_buyer","confirmed"),("hs-only","target_buyer","confirmed"),
        ("peer","supplier_peer","confirmed"),("mismatch","target_buyer","mismatch"),
        ("empty","unknown","unknown"),("unauthorized","target_buyer","confirmed")):
        add("prospect_candidates",id=name,company_name="Synthetic "+name,domain=name+".example",
            buyer_fit=fit,country_validation_status=country)
        if name=="empty":continue
        add("prospect_product_matches",id="match-"+name,candidate_id=name,product_code="AO-1010",
            match_type="strong",match_score=40,reason="Synthetic product evidence")
        add("prospect_contacts",id="contact-"+name,candidate_id=name,role_type="procurement",
            email="buyer@example.invalid",verification_status="likely" if name=="unverified" else "accepted")
        if name=="unverified":continue
        description="3812" if name=="hs-only" else "AO-1010 antioxidant"
        buyer="Unrelated buyer" if name=="wrong-buyer" else "Synthetic "+name
        metadata={"access_basis":"public_original","access_authorized":name!="unauthorized",
            "record_ref":"synthetic-"+name,"buyer_name":buyer,"buyer_domain":name+".example",
            "relation":"buyer_importer","direction":"import","product_description":description,
            "shipment_date":str(date.today()-timedelta(days=30)),"loading_port":"Qingdao"}
        add("prospect_evidence",id="trade-"+name,candidate_id=name,evidence_type="manual_trade_public",
            source_url="https://source.example/"+name,raw_text=buyer+" imports "+description,metadata_json=json.dumps(metadata))
    add("prospect_evidence",id="malformed",candidate_id="valid",evidence_type="manual_trade_public",
        source_url="https://source.example/malformed",raw_text="Synthetic malformed record",metadata_json="{")


def comparable(r):
    return {k:v for k,v in r.items() if k!="calculated_at"}


def run(admin,root,source):
    from psycopg import sql,errors
    report=verify_shape(admin,extended=True,schema="p3_prospect",keep=True,source_path=source)
    password=secrets.token_urlsafe(32)
    with admin.transaction():
        admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute(sql.SQL("CREATE ROLE p3_prospect_score LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(password)))
        admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_prospect_score")
        admin.execute("GRANT SELECT ON prospect_candidates,prospect_product_matches,prospect_contacts,prospect_evidence,discovery_products,prospect_scores TO p3_prospect_score")
        admin.execute("GRANT INSERT,UPDATE ON prospect_scores TO p3_prospect_score")
        admin.execute("GRANT SELECT,INSERT,UPDATE ON prospect_quality_scores TO p3_prospect_score")
        fixtures(admin,"%s")
    checks=0
    from database_runtime_factory import open_runtime
    from postgres_schema_preflight import verify_schema_shape
    from copy import deepcopy
    schema_contract,_,_=source_catalog(source_path=source)
    # The reviewed PG trigger mapping adds one target-only reservation table.
    schema_contract["active_task_reservations"]=[
        {"name":"task_id","type":"text","pk":1,"notnull":True},
        {"name":"channel","type":"text","pk":0,"notnull":True},
        {"name":"outbox_id","type":"text","pk":0,"notnull":True},
    ]
    factory_checks=0
    # Exercise the engine-bound factory with the existing authenticated
    # score role. This is not a production connection or Worker identity.
    with patch.dict(os.environ,{"CRM_DB_ENGINE":"postgresql"}),patch.object(db,"get_conn",side_effect=AssertionError("SQLite fallback")):
        with open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=schema_contract,max_size=1) as factory_pool:
            service=PrivateProspectScore(factory_pool)
            assert service.calculate("valid")["contact_score"]>0;factory_checks+=1
            with factory_pool.transaction(read_only=True) as c:
                assert tuple(c.execute("SELECT session_user,current_user,current_setting('transaction_read_only')").fetchone())==(ROLE,ROLE,"on");factory_checks+=1
        assert factory_pool._pool.closed;factory_checks+=1
        try:
            with open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=password,postgres_schema_contract=schema_contract,max_size=1) as failed_pool:
                raise ValueError("fixture exit")
        except ValueError:pass
        assert failed_pool._pool.closed;factory_checks+=1
        try:
            with open_runtime(postgres_root=root,postgres_role="unknown",postgres_password=password,postgres_schema_contract=schema_contract):pass
        except ValueError:factory_checks+=1
        else:raise AssertionError("Unknown role accepted")
        schema_checks=0
        def start_with(contract):
            return open_runtime(postgres_root=root,postgres_role=ROLE,postgres_password=password,
                postgres_schema_contract=contract,max_size=1)
        try:
            with start_with(None):raise AssertionError("Missing contract accepted")
        except ValueError:schema_checks+=1
        with start_with(schema_contract) as pool:
            with pool.transaction(read_only=True) as c:
                assert verify_schema_shape(c,schema=pool.schema,role=ROLE,expected=schema_contract)["tables"]==report["ordinary_tables"]+1;schema_checks+=1
                try:verify_schema_shape(c,schema=pool.schema,role="wrong_role",expected=schema_contract)
                except RuntimeError:schema_checks+=1
                else:raise AssertionError("Wrong preflight role accepted")
            with pool.transaction() as c:
                try:verify_schema_shape(c,schema=pool.schema,role=ROLE,expected=schema_contract)
                except RuntimeError:schema_checks+=1
                else:raise AssertionError("Read-write preflight accepted")
        missing=deepcopy(schema_contract)
        del missing["prospect_scores"]
        wrong_type=deepcopy(schema_contract)
        wrong_type["prospect_scores"][0]["type"]="bytea"
        wrong_pk=deepcopy(schema_contract)
        next(x for x in wrong_pk["prospect_scores"] if x["pk"])["notnull"]=True
        next(x for x in wrong_pk["prospect_scores"] if x["pk"])["pk"]=0
        for contract,reason in ((missing,"table contract"),(wrong_type,"column contract"),(wrong_pk,"primary key contract")):
            try:
                with start_with(contract):raise AssertionError("Incompatible contract accepted")
            except RuntimeError as exc:
                assert reason in str(exc);schema_checks+=1
        with admin.transaction():
            admin.execute("ALTER TABLE p3_prospect.prospect_scores ADD COLUMN fixture_schema_drift text")
        try:
            try:
                with start_with(schema_contract):raise AssertionError("Actual schema drift accepted")
            except RuntimeError as exc:
                assert "column contract" in str(exc);schema_checks+=1
        finally:
            with admin.transaction():
                admin.execute("ALTER TABLE p3_prospect.prospect_scores DROP COLUMN fixture_schema_drift")
        with start_with(schema_contract) as pool:
            assert PrivateProspectScore(pool).calculate("valid")["contact_score"]>0;schema_checks+=1
    print(json.dumps({"engine_schema_preflight_checks":schema_checks}),flush=True)
    print(json.dumps({"engine_runtime_factory_checks":factory_checks}),flush=True)
    with closing(db.get_conn(str(root/"score-fixture.sqlite"))) as local:
        db.init_db(local);fixtures(local,"?");local.commit()
        with RuntimePool(root,ROLE,password,max_size=2,timeout=5) as pool:
            service=PrivateProspectScore(pool)
            with patch.object(db,"get_conn",side_effect=AssertionError("Implicit SQLite fallback")):
                assert service.get("valid") is None;checks+=1
                results={}
                for name in ("valid","unverified","wrong-buyer","hs-only","peer","mismatch","empty","unauthorized"):
                    expected=S.recalculate(local,name)
                    actual=service.calculate(name)
                    assert comparable(actual)==comparable(expected),(name,actual,expected);checks+=1
                    assert service.get(name) is None;checks+=1
                    saved=service.recalculate(name)
                    assert comparable(saved)==comparable(expected);checks+=1
                    assert comparable(service.get(name))==comparable(expected);checks+=1
                    results[name]=actual
                assert results["valid"]["china_source_score"]==10 and results["valid"]["trade_score"]==25 and results["valid"]["freshness_score"]==5;checks+=1
                assert results["unverified"]["contact_score"]==0;checks+=1
                for name in ("wrong-buyer","hs-only","unauthorized"):
                    assert results[name]["trade_score"]==10 and results[name]["china_source_score"]==0;checks+=1
                assert results["peer"]["total_score"]<=39 and results["mismatch"]["total_score"]<=29;checks+=1
                try:service.calculate("missing")
                except ValueError:checks+=1
                else:raise AssertionError("Missing candidate accepted")
                with admin.transaction():
                    admin.execute("UPDATE p3_prospect.prospect_contacts SET verification_status='likely' WHERE candidate_id='valid'")
                assert service.recalculate("valid")["contact_score"]==0;checks+=1
                assert admin.execute("SELECT count(*) FROM p3_prospect.prospect_scores WHERE candidate_id='valid'").fetchone()[0]==1;checks+=1
                before=service.get("valid")
                with admin.transaction():
                    admin.execute("UPDATE p3_prospect.prospect_contacts SET verification_status='accepted' WHERE candidate_id='valid'")
                    admin.execute("ALTER TABLE p3_prospect.prospect_scores ADD CONSTRAINT fixture_score_rollback CHECK(candidate_id<>'valid' OR contact_score=0)")
                try:service.recalculate("valid")
                except errors.CheckViolation:checks+=1
                else:raise AssertionError("Expected score rollback")
                assert service.get("valid")==before;checks+=1
                try:
                    with pool.transaction() as c:c.execute("UPDATE prospect_candidates SET discovery_status='promoted_to_crm' WHERE id='valid'")
                except errors.InsufficientPrivilege:checks+=1
                else:raise AssertionError("Score role must not promote")
                assert admin.execute("SELECT count(*) FROM p3_prospect.customers").fetchone()[0]==0;checks+=1
            import prospect_purchase_application_evidence as H
            import prospect_product_readiness_v3 as P
            from prospect_score_repository import ProspectScoreRepository
            quality_checks=0
            def add_quality(c,marker):
                c.execute("UPDATE discovery_products SET application_keywords_json="+marker+" WHERE product_code='AO-1010'",('["PP","PVC"]',))
                for cid in ("valid","unverified","wrong-buyer","hs-only","peer","mismatch","empty","unauthorized"):
                    c.execute("UPDATE prospect_candidates SET website="+marker+" WHERE id="+marker,("https://"+cid+".example/",cid))
                for i,(url,text,prov) in enumerate((
                    ("https://valid.example/","We manufacture PP woven bags and PVC compounds. AO-1010 antioxidant.",None),
                    ("https://valid.example/news","AO-1010 antioxidant",None),
                    ("https://foreign.example/","AO-1010 antioxidant",None),
                    ("https://valid.example/old","AO-1010 antioxidant","cross_domain_identity_quarantined"),
                )):
                    c.execute("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,source_title,raw_text,provenance,created_at) VALUES("+",".join([marker]*8)+")",
                        ("quality-page-"+str(i),"valid","website_page",url,"homepage",text,prov,"2026-10-01"))
                c.execute("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,provenance,created_at) VALUES("+",".join([marker]*8)+")",
                    ("quality-verdict","valid","provider_triage","https://valid.example/",
                    json.dumps({"decision":"relevant_buyer","auto_relevant":True,"evidence_refs":[{"source_url":"https://valid.example/","excerpt":"We manufacture PP woven bags"}]}),
                    json.dumps({"provider_audit_id":"fixture"}),"agent_provider_triage_v1","2026-10-01"))
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                add_quality(admin,"%s")
            add_quality(local,"?");local.commit()
            for cid in ("valid","unverified","wrong-buyer","hs-only","peer","mismatch","empty","unauthorized"):
                lc=dict(local.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone())
                lp=H._official_pages(local,lc)
                la=H._app_profile(local,lc,lp)
                lt=H._purchase_profile(local,lc,la,[])
                profile={"application":la,"purchase":lt}
                expected=H.calculate_v3(local,cid,profile)
                H.persist_v3(local,expected)
                H.persist_profile(local,lc,la,lt)
                # Exercise the original profile persistence functions on the
                # isolated schema; no expansion of the score-only role grants.
                from postgres_prospect_discovery import _allocate
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                    admin.execute("SELECT pg_advisory_xact_lock(76431004)")
                    ar=ProspectScoreRepository(admin,dialect="postgresql")
                    ac=dict(ar.candidate(cid))
                    original_count=admin.execute("SELECT count(*) FROM prospect_evidence WHERE candidate_id=%s AND evidence_type IN ('website_page','manual_trade_public')",(cid,)).fetchone()[0]
                    H.persist_profile(admin,ac,la,lt,repository=ar,next_id=lambda:_allocate(admin,"PEV"))
                    H.persist_profile(admin,ac,la,lt,repository=ar,next_id=lambda:_allocate(admin,"PEV"))
                    assert admin.execute("SELECT count(*) FROM prospect_evidence WHERE candidate_id=%s AND provenance IN ('hq03:application:v1','hq03:purchase:v1')",(cid,)).fetchone()[0]==2;quality_checks+=1
                    old_app=admin.execute("SELECT id FROM prospect_evidence WHERE candidate_id=%s AND provenance='hq03:application:v1'",(cid,)).fetchone()[0]
                    H.persist_purchase_only(admin,ac,la,lt,repository=ar,next_id=lambda:_allocate(admin,"PEV"))
                    assert admin.execute("SELECT id FROM prospect_evidence WHERE candidate_id=%s AND provenance='hq03:application:v1'",(cid,)).fetchone()[0]==old_app;quality_checks+=1
                    assert admin.execute("SELECT count(*) FROM prospect_evidence WHERE candidate_id=%s AND evidence_type IN ('website_page','manual_trade_public')",(cid,)).fetchone()[0]==original_count;quality_checks+=1
                with pool.transaction() as c:
                    repo=ProspectScoreRepository(c,dialect="postgresql")
                    pc=dict(repo.candidate(cid))
                    pp=H._official_pages(c,pc,repository=repo)
                    pa=H._app_profile(c,pc,pp,repository=repo)
                    pt=H._purchase_profile(c,pc,pa,[],repository=repo)
                    assert pp==lp;quality_checks+=1
                    assert pa==la;quality_checks+=1
                    assert pt==lt;quality_checks+=1
                    actual=H.calculate_v3(c,cid,{"application":pa,"purchase":pt},repository=repo)
                    assert comparable(actual)==comparable(expected);quality_checks+=1
                    H.persist_v3(c,actual,repository=repo)
                    assert comparable(H.get_v3(c,cid,repository=repo))==comparable(expected);quality_checks+=1
                    assert P.grade_profile(c,pc,repository=repo)==P.grade_profile(local,lc);quality_checks+=1
                    assert P.semantic_verdict(c,pc,repository=repo)==P.semantic_verdict(local,lc);quality_checks+=1
                    assert H.read_profile(c,cid,repository=repo)==H.read_profile(local,cid);quality_checks+=1
                    assert comparable(H.calculate_v3(c,cid,repository=repo))==comparable(expected);quality_checks+=1
                assert tuple(admin.execute("SELECT discovery_status,total_score,crm_customer_id FROM p3_prospect.prospect_candidates WHERE id=%s",(cid,)).fetchone())==tuple(local.execute("SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id=?",(cid,)).fetchone());quality_checks+=1
            print(json.dumps({"prospect_quality_checks":quality_checks}),flush=True)
            # Original research entry points on both engines; network inputs
            # are deterministic fixtures and transaction ownership stays external on PG.
            import acquisition_quality_transition as AQT
            research_checks=0
            def research_stub(website,products,**kwargs):
                return {"pages":[{"url":website,"page_type":"homepage",
                    "text":"We manufacture PP woven sacks and PVC compounds for electric wire and cable."}],"errors":[]}
            def search_stub(*args,**kwargs):
                return [{"url":"https://trade.example/hint","title":"Synthetic importer",
                    "description":"Shipment search snippet only","provider":"fixture"}]
            def comparable_research(r):
                out={k:v for k,v in r.items() if k!="signal_ids"}
                if out.get("v3_score"):out["v3_score"]=comparable(out["v3_score"])
                # Freshly researched pages include an observation timestamp.
                return out
            with patch.object(H,"now_str",return_value="2026-11-28 10:00:00"):
                for cid in ("valid","unverified","empty"):
                    before=H.research_candidate(local,cid,researcher=research_stub,searcher=search_stub)
                    with admin.transaction():
                        admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                        admin.execute("SELECT pg_advisory_xact_lock(76431004)")
                        repo=ProspectScoreRepository(admin,dialect="postgresql")
                        actual=H.research_candidate(admin,cid,researcher=research_stub,searcher=search_stub,repository=repo,next_id=lambda:_allocate(admin,"PEV"))
                        assert comparable_research(actual)==comparable_research(before),(cid,actual,before);research_checks+=1
                        assert actual["safety"]["status_unchanged"] and actual["safety"]["v2_unchanged"];research_checks+=1
                    before=H.research_trade_only(local,cid,searcher=search_stub)
                    with admin.transaction():
                        admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                        admin.execute("SELECT pg_advisory_xact_lock(76431004)")
                        repo=ProspectScoreRepository(admin,dialect="postgresql")
                        actual=H.research_trade_only(admin,cid,searcher=search_stub,repository=repo,next_id=lambda:_allocate(admin,"PEV"))
                        assert comparable_research(actual)==comparable_research(before);research_checks+=1
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                repo=ProspectScoreRepository(admin,dialect="postgresql")
                assert AQT.current_states(admin,repository=repo)==AQT.current_states(local);research_checks+=1
                stamp="2026-11-28 10:00:00"
                baseline=AQT.capture(local,stamp,baseline_existing=True)
                assert AQT.capture(admin,stamp,baseline_existing=True,repository=repo)==baseline;research_checks+=1
                assert baseline["baseline"]>0 and baseline["inserted"]==0;research_checks+=1
                assert AQT.daily_counts(admin,"2026-11-28","2026-11-29",repository=repo)==dict.fromkeys(AQT.STAGES,0);research_checks+=1
                assert AQT.capture(admin,stamp,repository=repo)["inserted"]==0;research_checks+=1
                admin.execute("UPDATE prospect_candidates SET buyer_fit='target_buyer',country_validation_status='confirmed' WHERE id='empty'")
                local.execute("UPDATE prospect_candidates SET buyer_fit='target_buyer',country_validation_status='confirmed' WHERE id='empty'")
                later=AQT.capture(local,"2026-11-28 11:00:00")
                assert AQT.capture(admin,"2026-11-28 11:00:00",repository=repo)==later;research_checks+=1
                assert later["inserted"]>0;research_checks+=1
                assert AQT.daily_counts(admin,"2026-11-28","2026-11-29",repository=repo)==AQT.daily_counts(local,"2026-11-28","2026-11-29");research_checks+=1
            local.commit()
            import prospect_research_ledger_v2 as LEDGER
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                admin.execute("SELECT pg_advisory_xact_lock(76431004)")
                admin.execute("INSERT INTO customers(id,name,source_primary,domain) VALUES('ledger-fixture','Synthetic research','Prospect Discovery','ledger.example')")
                admin.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('ledger-prospect','Synthetic research','ledger-fixture')")
                local.execute("INSERT INTO customers(id,name,source_primary,domain) VALUES('ledger-fixture','Synthetic research','Prospect Discovery','ledger.example')")
                local.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('ledger-prospect','Synthetic research','ledger-fixture')")
                repo=ProspectScoreRepository(admin,dialect="postgresql")
                rows=[{"dimension":d,"claim":"Synthetic "+d,"source_url":"https://ledger.example/"+d,
                    "excerpt":"Synthetic official original quotation for "+d,"verification":LEDGER.VERIFICATION}
                    for d in ("identity","business","category")]
                def append_both(cid,rows,secondary=False):
                    expected=LEDGER.append_verified(local,cid,rows,secondary=secondary)
                    actual=LEDGER.append_verified(admin,cid,rows,secondary=secondary,repository=repo,next_id=lambda:_allocate(admin,"PEV"))
                    assert actual==expected
                    return actual
                assert append_both("ledger-fixture",rows)["inserted"]==3;research_checks+=1
                assert append_both("ledger-fixture",rows)["duplicates"]==3;research_checks+=1
                assert append_both("ledger-fixture",[dict(rows[0],verification="model_claim")])["inserted"]==0;research_checks+=1
                assert not append_both("missing",rows)["linked"];research_checks+=1
                assert append_both("ledger-fixture",[dict(rows[0],verification=LEDGER.SECONDARY_VERIFICATION)],True)["inserted"]==1;research_checks+=1
                def verified(r):
                    return sorted([{k:v for k,v in x.items() if k not in {"evidence_id","observed_at"}} for x in r],key=lambda x:x["dimension"])
                assert verified(LEDGER.read_verified(admin,"ledger-fixture",repository=repo))==verified(LEDGER.read_verified(local,"ledger-fixture"));research_checks+=1
                assert LEDGER.read_secondary(admin,"ledger-fixture",repository=repo)==LEDGER.read_secondary(local,"ledger-fixture");research_checks+=1
                admin.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('ledger-ambiguous','Synthetic ambiguous','ledger-fixture')")
                local.execute("INSERT INTO prospect_candidates(id,company_name,crm_customer_id) VALUES('ledger-ambiguous','Synthetic ambiguous','ledger-fixture')")
                assert not append_both("ledger-fixture",rows)["linked"];research_checks+=1
                # Keep the protected synthetic customer until the disposable
                # cluster is torn down; do not bypass customer_guard.
            local.commit()
            print(json.dumps({"prospect_research_checks":research_checks}),flush=True)
        from postgres_prospect_discovery import PrivateProspectDiscovery
        from prospect_discovery_repository import DiscoveryRepository,INSERT_FIELDS
        import prospect_discovery_service as D
        from concurrent.futures import ThreadPoolExecutor
        import threading
        discovery_password=secrets.token_urlsafe(32)
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
            admin.execute(sql.SQL("CREATE ROLE p3_prospect_discovery LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS PASSWORD {}").format(sql.Literal(discovery_password)))
            admin.execute("GRANT USAGE ON SCHEMA p3_prospect TO p3_prospect_discovery")
            admin.execute("GRANT SELECT ON prospect_candidates,prospect_product_matches,prospect_contacts,prospect_evidence,discovery_products,prospect_scores,discovery_runs TO p3_prospect_discovery")
            admin.execute("GRANT SELECT(id,domain,norm_name,aliases) ON customers TO p3_prospect_discovery")
            for table in INSERT_FIELDS:
                admin.execute(sql.SQL("GRANT INSERT ({}) ON {} TO p3_prospect_discovery").format(
                    sql.SQL(",").join(map(sql.Identifier,INSERT_FIELDS[table])),sql.Identifier(table)))
            admin.execute("GRANT UPDATE(match_type,match_score,reason,evidence_count,updated_at) ON prospect_product_matches TO p3_prospect_discovery")
            admin.execute("GRANT INSERT,UPDATE ON prospect_scores TO p3_prospect_discovery")
            admin.execute("INSERT INTO discovery_runs(id,status) VALUES('fixture-discovery','running')")
            admin.execute("INSERT INTO customers(id,name,norm_name,domain,aliases) VALUES('CRM-SYN','Existing Polymers Ltd','existing polymers','existing.example','[\"Syn Alias\"]')")
            admin.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name) VALUES('domainless','Domainless Polymer','domainless polymer')")
        local.execute("INSERT INTO customers(id,name,norm_name,domain,aliases) VALUES('CRM-SYN','Existing Polymers Ltd','existing polymers','existing.example','[\"Syn Alias\"]')")
        local.execute("INSERT INTO prospect_candidates(id,company_name,normalized_name) VALUES('domainless','Domainless Polymer','domainless polymer')")
        local.commit()
        discovery_checks=0
        with RuntimePool(root,"p3_prospect_discovery",discovery_password,max_size=4,timeout=5) as pool:
            discovery=PrivateProspectDiscovery(pool)
            for name,url in (("Synthetic valid","https://valid.example/"),("Existing Polymers Ltd","https://existing.example/"),
                    ("Existing Polymers Ltd","https://different.example/"),("Domainless Polymer","https://new-domain.example/"),
                    ("Syn Alias",None),("About Us","https://unknown.example/")):
                expected=D.dedup_candidate(local,company_name=name,website=url)
                assert discovery.dedup(company_name=name,website=url)==expected;discovery_checks+=1
            def intake(name="FictPolymer Ltd",host="fictpolymer.example",pages=None,**kw):
                return discovery.persist_official_pages(run_id="fixture-discovery",researched_name=name,
                    website="https://"+host+"/",target_country="India",
                    pages=pages if pages is not None else [{"url":"https://"+host+"/","page_type":"homepage",
                        "text":name+". We manufacture masterbatch in India using AO-1010 antioxidant."}],**kw)
            first=intake()
            assert first["status"]=="created" and first["evidence_added"]==2 and first["matches_changed"]==1,first;discovery_checks+=1
            cid=first["candidate_id"]
            assert intake()=={**first,"status":"existing","evidence_added":0,"matches_changed":0};discovery_checks+=1
            assert admin.execute("SELECT discovery_status FROM p3_prospect.prospect_candidates WHERE id=%s",(cid,)).fetchone()[0]=="discovered";discovery_checks+=1
            assert admin.execute("SELECT count(*) FROM p3_prospect.prospect_evidence WHERE candidate_id=%s",(cid,)).fetchone()[0]==2;discovery_checks+=1
            assert admin.execute("SELECT total_score FROM p3_prospect.prospect_scores WHERE candidate_id=%s",(cid,)).fetchone()[0]==first["v2_score"];discovery_checks+=1
            more=intake(pages=[{"url":"https://fictpolymer.example/","page_type":"homepage","text":"FictPolymer Ltd. We manufacture masterbatch in India using AO-1010 antioxidant."},
                {"url":"https://fictpolymer.example/products","page_type":"product","text":"AO-1010 antioxidant"}])
            assert more["status"]=="existing" and more["evidence_added"]==2 and more["matches_changed"]==1,more;discovery_checks+=1
            assert admin.execute("SELECT evidence_count FROM p3_prospect.prospect_product_matches WHERE candidate_id=%s",(cid,)).fetchone()[0]==2;discovery_checks+=1
            assert intake(name="Existing Polymers Ltd",host="existing.example")["status"]=="existing_crm_customer";discovery_checks+=1
            assert intake(name="Domainless Polymer",host="new-domain.example")["status"]=="duplicate_requires_review";discovery_checks+=1
            assert intake(name="Different Polymer Ltd",host="fictpolymer.example")["status"]=="duplicate_requires_review";discovery_checks+=1
            assert intake(name="NoMatch Polymer Ltd",host="nomatch.example",pages=[
                {"url":"https://nomatch.example/","page_type":"homepage","text":"NoMatch Polymer Ltd. We manufacture plastic products in India."}])["status"]=="no_specific_match";discovery_checks+=1
            try:
                discovery.persist_official_pages(run_id="missing",researched_name="FictPolymer Ltd",
                    website="https://fictpolymer.example/",target_country="India",
                    pages=[{"url":"https://fictpolymer.example/","page_type":"homepage","text":"FictPolymer Ltd. We manufacture masterbatch in India using AO-1010 antioxidant."}])
            except ValueError:discovery_checks+=1
            else:raise AssertionError("Missing run accepted")
            try:intake(pages=[{"url":"https://foreign.example/","page_type":"homepage","text":"Synthetic"}])
            except ValueError:discovery_checks+=1
            else:raise AssertionError("Cross-domain evidence accepted")
            # Common insert/update rules with NULL-safe keys and evidence count.
            local.execute("INSERT INTO prospect_candidates(id,company_name) VALUES('evidence-parity','Synthetic evidence')")
            with admin.transaction():
                admin.execute("INSERT INTO p3_prospect.prospect_candidates(id,company_name) VALUES('evidence-parity','Synthetic evidence')")
            for marker,conn in (("sqlite",local),):
                repo=DiscoveryRepository(conn,dialect=marker)
                with pool.transaction() as c:
                    pg=DiscoveryRepository(c,dialect="postgresql")
                    for i,title in enumerate(("AO category","HALS category","AO category")):
                        kw=dict(candidate_id="evidence-parity",product_code=None,evidence_type="category_opportunity",
                            source_url="https://example.invalid/category",source_title=title,raw_text="Synthetic",confidence=.5)
                        assert repo.evidence_once(lambda:f"test-category-{i}",**kw)==pg.evidence_once(lambda:f"test-category-{i}",**kw);discovery_checks+=1
                    for i,(typ,score,count) in enumerate((("medium",25,1),("strong",40,2),("medium",25,3),("weak",5,1))):
                        m={"product_code":"AO-1010","match_type":typ,"match_score":score,"reason":typ,"evidence_count":count}
                        assert repo.upsert_match(lambda:f"test-match-{i}","evidence-parity",m)==pg.upsert_match(lambda:f"test-match-{i}","evidence-parity",m);discovery_checks+=1
                    assert tuple(c.execute("SELECT match_type,match_score,evidence_count FROM prospect_product_matches WHERE candidate_id='evidence-parity'").fetchone())==("strong",40,3);discovery_checks+=1
            gate=threading.Barrier(2)
            def race(_):
                gate.wait()
                return intake(name="RacePolymer Ltd",host="racepolymer.example")
            with ThreadPoolExecutor(max_workers=2) as ex:
                race_results=list(ex.map(race,range(2)))
            assert sorted(x["status"] for x in race_results)==["created","existing"];discovery_checks+=1
            assert len({x["candidate_id"] for x in race_results})==1;discovery_checks+=1
            with admin.transaction():
                admin.execute("ALTER TABLE p3_prospect.prospect_evidence ADD CONSTRAINT fixture_discovery_failure CHECK(source_url<>'https://rollbackpolymer.example/')")
            try:intake(name="RollbackPolymer Ltd",host="rollbackpolymer.example")
            except errors.CheckViolation:discovery_checks+=1
            else:raise AssertionError("Expected atomic evidence rollback")
            assert not admin.execute("SELECT 1 FROM p3_prospect.prospect_candidates WHERE domain='rollbackpolymer.example'").fetchone();discovery_checks+=1
            assert admin.execute("SELECT count(*) FROM p3_prospect.customers").fetchone()[0]==2;discovery_checks+=1
        print(json.dumps({"prospect_discovery_checks":discovery_checks}),flush=True)
        import prospect_promotion_service as PPS
        import prospect_crm_research_transfer as TRANSFER
        from prospect_promotion_repository import PromotionRepository
        from importers import common as C
        promotion_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
            repo=PromotionRepository(admin,dialect="postgresql")
            for name in ("valid","unverified","wrong-buyer","hs-only","peer","mismatch","empty","unauthorized"):
                actual=PPS.promotion_guard(admin,name,repository=repo)
                expected=PPS.promotion_guard(local,name)
                actual["v2_score"]=comparable(actual["v2_score"])
                expected["v2_score"]=comparable(expected["v2_score"])
                assert actual==expected,(name,actual,expected);promotion_checks+=1
                assert PPS.category_promotion_preflight(admin,name,repository=repo)==PPS.category_promotion_preflight(local,name);promotion_checks+=1
            for kw in ({"domain":"existing.example"},{"name":"Syn Alias"},{"name":"Existing Polymers Ltd","domain":"existing.net"},
                       {"email":"buyer@existing.example"},{"name":"No such customer"},{"phone":"+15550001001"}):
                assert C.find_customer(admin,repository=repo,**kw)==C.find_customer(local,**kw);promotion_checks+=1
            with patch.object(TRANSFER,"now_str",return_value="2026-11-28 10:00:00"):
                # Compare full original snapshot on a fixture with identical source rows.
                candidate,evidence,matches=PPS._candidate_bundle(local,"evidence-parity")
                pg_candidate,pg_evidence,pg_matches=PPS._candidate_bundle(admin,"evidence-parity",repository=repo)
                # Insertion timestamps may differ; normalize only the generated fixture timestamps.
                for old,new in ((candidate,pg_candidate),*zip(evidence,pg_evidence),*zip(matches,pg_matches)):
                    for k in ("created_at","updated_at","observed_at"):
                        if k in old:old[k]=new[k]
                expected=TRANSFER.prepare(local,candidate,evidence,matches)
                actual=TRANSFER.prepare(admin,pg_candidate,pg_evidence,pg_matches,repository=repo)
                assert actual==expected,(actual,expected);promotion_checks+=1
                assert TRANSFER.persist(admin,"CRM-SYN","evidence-parity",actual,repository=repo)==TRANSFER.persist(local,"CRM-SYN","evidence-parity",expected);promotion_checks+=1
                assert TRANSFER.persist(admin,"CRM-SYN","evidence-parity",{**actual,"snapshot_hash":"different"},repository=repo)==actual["snapshot_hash"];promotion_checks+=1
            assert admin.execute("SELECT count(*) FROM customers").fetchone()[0]==2;promotion_checks+=1
            assert admin.execute("SELECT count(*) FROM email_outbox").fetchone()[0]==0;promotion_checks+=1
            assert admin.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0]==0;promotion_checks+=1
        print(json.dumps({"prospect_promotion_preflight_checks":promotion_checks}),flush=True)
        # Exercise the original manual promotion entry (not a second writer).
        # The fixture explicitly enables procurement initialization but not
        # the still-unadapted post-promotion worker.
        import multi_sales_identity as MS
        import prospect_procurement_first_v3 as PROCUREMENT
        stamp="2026-11-28 10:00:00"
        def add_promotion(c,marker,cid):
            def insert(table,fields):
                c.execute("INSERT INTO "+table+"("+",".join(fields)+") VALUES("+",".join([marker]*len(fields))+")",tuple(fields.values()))
            host=cid+".example"
            insert("prospect_candidates",dict(id=cid,company_name="Synthetic "+cid+" Polymer Ltd",
                domain=host,website="https://"+host+"/",country="India",target_country="India",
                country_validation_status="confirmed",buyer_fit="target_buyer",discovery_status="qualified",
                review_priority=90,total_score=85,created_at=stamp,updated_at=stamp))
            insert("prospect_product_matches",dict(id=cid+"-match",candidate_id=cid,product_code="AO-1010",match_type="strong",match_score=40,reason="Synthetic official grade evidence",evidence_count=1,created_at=stamp,updated_at=stamp))
            insert("prospect_evidence",dict(id=cid+"-page",candidate_id=cid,evidence_type="website_page",
                source_url="https://"+host+"/products",source_title="products",
                raw_text="Our products include AO-1010 antioxidant for polypropylene masterbatch. We manufacture polymer compounds in India.",
                confidence=.9,created_at=stamp,observed_at=stamp))
            for suffix,verification in (("accepted","accepted"),("likely","likely")):
                insert("prospect_contacts",dict(id=cid+"-"+suffix,candidate_id=cid,name="Synthetic "+suffix,
                    email=suffix+"@"+host,role_type="procurement",job_title="Procurement",verification_status=verification,
                    source_type="company_contact",source_url="https://"+host+"/contact",confidence=.9,created_at=stamp,updated_at=stamp))
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
            admin.execute("CREATE TABLE events_fts(event_id text PRIMARY KEY,customer_id text,customer_name text,subject text,body text,outcome text,products text)")
            admin.execute("CREATE TABLE business_id_counters(entity text PRIMARY KEY,n bigint NOT NULL CHECK(n>=0))")
            for table in ("customers","contacts","events","tasks"):
                admin.execute("INSERT INTO business_id_counters VALUES(%s,0)",(table,))
            admin.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES(%s,'synthetic-owner','Synthetic Owner','admin','active') ON CONFLICT(id) DO NOTHING",(MS.ALEX_ID,))
            add_promotion(admin,"%s","manual-promotion")
            add_promotion(admin,"%s","rollback-promotion")
        add_promotion(local,"?","manual-promotion")
        add_promotion(local,"?","rollback-promotion")
        local.commit()
        writes=0
        with patch.dict(os.environ,{"CRM_PROSPECT_PROCUREMENT_FIRST_V3":"1","CRM_PROSPECT_POST_PROMOTION_V3":"0"}),patch.object(db,"now_str",return_value=stamp),patch.object(PPS,"now_str",return_value=stamp),patch.object(TRANSFER,"now_str",return_value=stamp),patch.object(PROCUREMENT,"now_str",return_value=stamp):
            expected=PPS.promote_candidate(local,"manual-promotion",actor="test",actor_user_id=MS.ALEX_ID)
            local.commit()
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                repo=PromotionRepository(admin,dialect="postgresql",id_allocator=lambda t:admin.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0])
                actual=PPS.promote_candidate(admin,"manual-promotion",actor="test",actor_user_id=MS.ALEX_ID,repository=repo)
                keys=("created","customer_id","contact_ids","event_id","task_id","next_action","research_only_admission")
                assert {k:actual[k] for k in keys}=={k:expected[k] for k in keys};writes+=1
                cid=actual["customer_id"]
                assert len(actual["contact_ids"])==1;writes+=1
                assert tuple(admin.execute("SELECT status,owner_user_id,source_ref FROM customers WHERE id=%s",(cid,)).fetchone())==("待背调",MS.ALEX_ID,"manual-promotion");writes+=1
                assert tuple(admin.execute("SELECT task_type,processing_state,is_send,requires_approval FROM tasks WHERE id=%s",(actual["task_id"],)).fetchone())==("prospect_business_research_v2","research_due",0,0);writes+=1
                assert admin.execute("SELECT status FROM crm_procurement_research WHERE customer_id=%s",(cid,)).fetchone()[0]=="deferred";writes+=1
                assert admin.execute("SELECT count(*) FROM customer_assignment_history WHERE customer_id=%s",(cid,)).fetchone()[0]==1;writes+=1
                assert admin.execute("SELECT count(*) FROM change_log WHERE entity='prospect_candidates' AND entity_id='manual-promotion'").fetchone()[0]==2;writes+=1
                assert admin.execute("SELECT count(*) FROM crm_prospect_research_snapshots WHERE customer_id=%s",(cid,)).fetchone()[0]==1;writes+=1
                assert tuple(admin.execute("SELECT event_id,customer_id,subject,body FROM events_fts WHERE event_id=%s",(actual["event_id"],)).fetchone())==tuple(local.execute("SELECT event_id,customer_id,subject,body FROM events_fts WHERE event_id=?",(expected["event_id"],)).fetchone());writes+=1
                assert PPS.promote_candidate(admin,"manual-promotion",actor="test",actor_user_id=MS.ALEX_ID,repository=repo)["idempotent"];writes+=1
                assert admin.execute("SELECT count(*) FROM email_outbox").fetchone()[0]==0 and admin.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0]==0;writes+=1
                admin.execute("ALTER TABLE events ADD CONSTRAINT fixture_promotion_fail CHECK(customer_id<>'CUS-0002')")
                try:PPS.promote_candidate(admin,"rollback-promotion",actor="test",actor_user_id=MS.ALEX_ID,repository=repo)
                except errors.CheckViolation:writes+=1
                else:raise AssertionError("Expected original promotion savepoint rollback")
                assert not admin.execute("SELECT 1 FROM customers WHERE source_ref='rollback-promotion'").fetchone();writes+=1
                assert tuple(admin.execute("SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id='rollback-promotion'").fetchone())==("qualified",None);writes+=1
                assert not admin.execute("SELECT 1 FROM crm_prospect_research_snapshots WHERE candidate_id='rollback-promotion'").fetchone();writes+=1
                assert not admin.execute("SELECT 1 FROM prospect_scores WHERE candidate_id='rollback-promotion'").fetchone();writes+=1
                assert admin.execute("SELECT n FROM business_id_counters WHERE entity='customers'").fetchone()[0]==1;writes+=1
        print(json.dumps({"prospect_promotion_write_checks":writes}),flush=True)
        import prospect_post_promotion_v3 as POST
        import prospect_research_v2_worker as V2
        import prospect_inventory_v3 as INV
        auto_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
            admin.execute("ALTER TABLE events DROP CONSTRAINT fixture_promotion_fail")
            add_promotion(admin,"%s","automatic-promotion")
            add_promotion(admin,"%s","post-manual-promotion")
        for name in ("automatic-promotion","post-manual-promotion"):
            add_promotion(local,"?",name)
        local.commit()
        with patch.dict(os.environ,{PROCUREMENT.FLAG:"1","CRM_PROSPECT_POST_PROMOTION_V3":"1",V2.COHORT_FLAG:"",V2.ROLLOUT_FLAG:"",V2.FLAG:"1"}),patch.object(db,"now_str",return_value=stamp),patch.object(PPS,"now_str",return_value=stamp),patch.object(TRANSFER,"now_str",return_value=stamp),patch.object(PROCUREMENT,"now_str",return_value=stamp),patch.object(POST,"now_str",return_value=stamp):
            for name,actor in (("automatic-promotion","daily_acquisition"),("post-manual-promotion","test")):
                expected=PPS.promote_candidate(local,name,actor=actor,actor_user_id=MS.ALEX_ID)
                local.commit()
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                    repo=PromotionRepository(admin,dialect="postgresql",id_allocator=lambda t:admin.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0])
                    actual=PPS.promote_candidate(admin,name,actor=actor,actor_user_id=MS.ALEX_ID,repository=repo)
                    for k in ("customer_id","contact_ids","event_id","task_id","next_action","research_only_admission"):
                        assert actual[k]==expected[k],(k,actual,expected)
                    auto_checks+=1
                    assert actual["next_action"]=="research";auto_checks+=1
                    cid=actual["customer_id"];tid=actual["task_id"]
                    fields="task_type,processing_state,is_send,requires_approval,action,note"
                    pg=tuple(admin.execute("SELECT "+fields+" FROM tasks WHERE id=%s",(tid,)).fetchone())
                    sq=tuple(local.execute("SELECT "+fields+" FROM tasks WHERE id=?",(tid,)).fetchone())
                    assert pg==sq and pg[:4]==(POST.TYPE,POST.WAIT,0,0),(pg,sq);auto_checks+=1
                    assert POST.evidence(admin,cid,repository=repo)==POST.evidence(local,cid);auto_checks+=1
                    assert PROCUREMENT.assessment(admin,cid,repository=repo)==PROCUREMENT.assessment(local,cid);auto_checks+=1
                    assert admin.execute("SELECT count(*) FROM tasks WHERE customer_id=%s",(cid,)).fetchone()[0]==1;auto_checks+=1
                    assert admin.execute("SELECT count(*) FROM change_log WHERE entity='tasks' AND entity_id=%s AND field='post_promotion_v3'",(tid,)).fetchone()[0]==1;auto_checks+=1
                    assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id=%s",(cid,)).fetchone()[0]==0;auto_checks+=1
                    assert admin.execute("SELECT count(*) FROM whatsapp_outbox WHERE customer_id=%s",(cid,)).fetchone()[0]==0;auto_checks+=1
                    # RuntimePool places pg_catalog first on its search path.
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    assert PROCUREMENT.linked(admin,cid,repository=repo)==PROCUREMENT.linked(local,cid);auto_checks+=1
                    assert PROCUREMENT.assessment(admin,cid,repository=repo)==PROCUREMENT.assessment(local,cid);auto_checks+=1
                    assert repo.row("shadow_table") is not None;auto_checks+=1
        print(json.dumps({"prospect_post_promotion_checks":auto_checks}),flush=True)
        # Reuse the original production-category test's synthetic rows, not
        # historical CRM snapshots or actual customer records.
        import test_prospect_category_production as CAT_FIX
        import prospect_category_promotion_service as CAT
        fixture=CAT_FIX.ProductionCategoryTests()
        category_checks=0
        try:
            fixture.setUp()
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO p3_prospect,pg_catalog")
                for table in ("prospect_candidates","prospect_evidence","prospect_contacts"):
                    for row in fixture.conn.execute("SELECT * FROM "+table):
                        values=dict(row)
                        columns=list(values)
                        sql_text="INSERT INTO "+table+"("+",".join(columns)+") VALUES("
                        local.execute(sql_text+",".join(["?"]*len(columns))+")",tuple(values.values()))
                        admin.execute(sql_text+",".join(["%s"]*len(columns))+")",tuple(values.values()))
            local.commit()
            with patch.dict(os.environ,{PROCUREMENT.FLAG:"1","CRM_PROSPECT_POST_PROMOTION_V3":"1",V2.COHORT_FLAG:"",V2.ROLLOUT_FLAG:"",V2.FLAG:"1"}),patch.object(db,"now_str",return_value=stamp),patch.object(PPS,"now_str",return_value=stamp),patch.object(TRANSFER,"now_str",return_value=stamp),patch.object(PROCUREMENT,"now_str",return_value=stamp),patch.object(POST,"now_str",return_value=stamp):
                cid="PRO-PROD"
                expected=PPS.category_promotion_preflight(local,cid)
                with admin.transaction():
                    admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                    repo=PromotionRepository(admin,dialect="postgresql",id_allocator=lambda t:admin.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0])
                    actual=PPS.category_promotion_preflight(admin,cid,repository=repo)
                    assert actual==expected and actual["eligible"],(actual,expected);category_checks+=1
                    args=dict(actor="human_category_review",actor_user_id=MS.ALEX_ID,
                        category_review_hash=actual["review_hash"],category_confirmation=CAT.REQUIRED_CONFIRMATION,category_note=CAT_FIX.NOTE)
                    for invalid in (dict(category_review_hash="stale-review"),dict(category_confirmation=""),dict(category_note=""),dict(actor="daily_acquisition")):
                        try:PPS.promote_candidate(admin,cid,repository=repo,**{**args,**invalid})
                        except PPS.PromotionError:category_checks+=1
                        else:raise AssertionError("Invalid category review accepted")
                    assert not admin.execute("SELECT 1 FROM customers WHERE source_ref=%s",(cid,)).fetchone();category_checks+=1
                    assert not admin.execute("SELECT 1 FROM prospect_scores WHERE candidate_id=%s",(cid,)).fetchone();category_checks+=1
                    expected=PPS.promote_candidate(local,cid,**args)
                    local.commit()
                    actual=PPS.promote_candidate(admin,cid,repository=repo,**args)
                    for k in ("created","customer_id","contact_ids","event_id","task_id","next_action","category_promotion","category_review_hash","outbound_authorized"):
                        assert actual[k]==expected[k],(k,actual[k],expected[k])
                    category_checks+=1
                    assert actual["category_promotion"] and actual["outbound_authorized"] is False;category_checks+=1
                    customer=actual["customer_id"]
                    assert admin.execute("SELECT count(*) FROM contacts WHERE customer_id=%s",(customer,)).fetchone()[0]==1;category_checks+=1
                    assert admin.execute("SELECT count(*) FROM tasks WHERE customer_id=%s",(customer,)).fetchone()[0]==1;category_checks+=1
                    assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id=%s",(customer,)).fetchone()[0]==0;category_checks+=1
                    assert admin.execute("SELECT count(*) FROM whatsapp_outbox WHERE customer_id=%s",(customer,)).fetchone()[0]==0;category_checks+=1
                    assert "具体 SKU 采购未证实" in admin.execute("SELECT notes FROM customers WHERE id=%s",(customer,)).fetchone()[0];category_checks+=1
                    assert admin.execute("SELECT count(*) FROM change_log WHERE entity='prospect_candidates' AND entity_id=%s AND actor='human_category_review'",(cid,)).fetchone()[0]==2;category_checks+=1
                    try:PPS.promote_candidate(admin,cid,repository=repo,**args)
                    except PPS.PromotionError:category_checks+=1
                    else:raise AssertionError("Category review replay accepted")
                    assert admin.execute("SELECT count(*) FROM customers WHERE source_ref=%s",(cid,)).fetchone()[0]==1;category_checks+=1
        finally:
            fixture.doCleanups()
        print(json.dumps({"prospect_category_promotion_checks":category_checks}),flush=True)
        import datetime as dt
        import prospect_contact_role_intelligence as RI
        role_checks=0
        candidate={"id":"manual-promotion","domain":"manual-promotion.example",
                   "website":"https://manual-promotion.example","discovery_status":"qualified"}
        url="https://manual-promotion.example/team"
        contact={"name":"Alice Example","job_title":"Procurement Manager","role_type":"procurement",
                 "email":"alice@manual-promotion.example","verification_status":"accepted",
                 "source_type":"company_team_page","source_url":url}
        excerpt="Alice Example, Procurement Manager, alice@manual-promotion.example handles supplier onboarding."
        moment=dt.datetime.now()
        fresh=moment.strftime("%Y-%m-%d %H:%M:%S")
        old=(moment-dt.timedelta(days=RI.MAX_SOURCE_AGE_DAYS+1)).strftime("%Y-%m-%d %H:%M:%S")
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql")
            def proof():
                sq=RI.named_buyer_page_proof(local,candidate,contact,now=moment)
                pg=RI.named_buyer_page_proof(admin,candidate,contact,now=moment,repository=repo)
                assert sq==pg
                return pg
            assert proof() is None;role_checks+=1
            for c,marker in ((local,"?"),(admin,"%s")):
                c.execute("INSERT INTO prospect_contacts(id,candidate_id,name,job_title,role_type,email,verification_status,source_type,source_url,source_text) VALUES("+",".join([marker]*10)+")",
                    ("role-fixture","manual-promotion",contact["name"],contact["job_title"],contact["role_type"],contact["email"],"accepted",contact["source_type"],url,excerpt))
                c.execute("INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,created_at) VALUES("+",".join([marker]*6)+")",
                    ("role-page","manual-promotion","website_page",url,excerpt,old))
            assert proof() is None;role_checks+=1
            local.execute("UPDATE prospect_evidence SET created_at=? WHERE id='role-page'",(fresh,))
            admin.execute("UPDATE prospect_evidence SET created_at=%s WHERE id='role-page'",(fresh,))
            result=proof()
            assert result["kind"]=="named_official_buyer_role" and result["purchase_proven"] is False and result["outbound_authorized"] is False;role_checks+=1
            crm_contact={"name":contact["name"],"role":contact["job_title"],"email":contact["email"],"role_class":"procurement","email_type":"personal"}
            assert PROCUREMENT.source_proof(local,candidate,crm_contact)==PROCUREMENT.source_proof(admin,candidate,crm_contact,repository=repo)==True;role_checks+=1
            ambiguous=excerpt+" bob@manual-promotion.example"
            local.execute("UPDATE prospect_evidence SET raw_text=? WHERE id='role-page'",(ambiguous,))
            admin.execute("UPDATE prospect_evidence SET raw_text=%s WHERE id='role-page'",(ambiguous,))
            assert proof() is None;role_checks+=1
            assert PROCUREMENT.source_proof(local,candidate,crm_contact)==PROCUREMENT.source_proof(admin,candidate,crm_contact,repository=repo)==False;role_checks+=1
        local.commit()
        print(json.dumps({"prospect_contact_role_checks":role_checks}),flush=True)
        import copy
        import lanjing_procurement_contact_research_service as PCR
        import lanjing_contact_research_context as CONTEXT
        import shared_business_evidence as SHARED
        procurement_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql",id_allocator=lambda t:admin.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0])
            def both(sql_text,args=()):
                local.execute(sql_text,args)
                admin.execute(sql_text.replace("?","%s"),args)
            customer_id="CUS-PROC-SYN"
            both("INSERT INTO customers(id,name,domain,country,status,owner_user_id,source_primary) VALUES(?,?,?,?,?,?,?)",
                 (customer_id,"Synthetic Polymer Ltd","example.org","India","待背调",MS.ALEX_ID,"Customer Intake"))
            both("INSERT INTO contacts(id,customer_id,name,email,role,role_class,source,verify_result,is_do_not_send) VALUES(?,?,?,?,?,?,?,?,?)",
                 ("CON-PROC-CARD",customer_id,"Card Buyer","cardbuyer@example.org","Procurement Manager","procurement","Customer Intake business card:INT-PROC-SYN","待核验",0))
            both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                 ("INT-PROC-SYN",MS.ALEX_ID,"business_card","fixture","created_hold",customer_id,"历史展会名片；候选联系人：姓名：Card Buyer；邮箱：cardbuyer@example.org；岗位：Procurement Manager",stamp,stamp))
            for id_,name,email,role,dnc,owner in (
                ("CON-PROC-OLD",None,"existing@example.org","sales",0,customer_id),
                ("CON-PROC-HOLD",None,"held@example.org","sales",1,customer_id),
                ("CON-PROC-CONFLICT","Other Buyer","other@example.org","Procurement",0,"CRM-SYN"),
            ):
                both("INSERT INTO contacts(id,customer_id,name,email,role,verify_result,is_do_not_send) VALUES(?,?,?,?,?,?,?)",
                     (id_,owner,name,email,role,"待核验",dnc))
            leads=[{"category":"ai_live_public_source","unopened_research_hints":[{"name":"Unopened Lead",
                "reported_role":"Purchasing","source_url":"https://example.org/unopened",
                "evidence_grade":"model_citation_unopened","model_excerpt_for_followup":"Unconfirmed excerpt"}]}]
            both("INSERT INTO crm_procurement_research(customer_id,version,status,queries_json,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                 (customer_id,PCR.VERSION,"deferred",json.dumps(leads),stamp,stamp))
            customer=dict(repo.row("post_customer",customer_id))
            def finding(name,email,excerpt=None,source="https://example.org/team"):
                return {"name":name,"email":email,"role":"Procurement Manager","role_class":"procurement",
                        "source_url":source,"excerpt":excerpt if excerpt is not None else name+" "+str(email or ""),
                        "fetched":True,"category":"official_company_website","company_association":"same_domain"}
            result={"findings":[finding("New Buyer","newbuyer@example.org"),
                    finding("Existing Buyer","existing@example.org"),
                    finding("Held Buyer","held@example.org"),
                    finding("Other Buyer","other@example.org"),
                    finding("Name Only",None),
                    finding("No Literal","invented@example.org","No Literal Procurement Manager")]}
            before={table:admin.execute("SELECT count(*) FROM "+table).fetchone()[0] for table in ("email_outbox","whatsapp_outbox","tasks")}
            expected=PCR.persist(local,customer,copy.deepcopy(result))
            actual=PCR.persist(admin,customer,copy.deepcopy(result),repository=repo)
            assert actual==expected,(actual,expected);procurement_checks+=1
            assert len(actual["created"])==3 and len(actual["conflicts"])==1;procurement_checks+=1
            assert PCR.persist(admin,customer,copy.deepcopy(result),repository=repo)==PCR.persist(local,customer,copy.deepcopy(result));procurement_checks+=1
            assert not PCR.persist(admin,customer,copy.deepcopy(result),repository=repo)["created"];procurement_checks+=1
            cols="id,name,email,role,role_class,notes,verify_result,email_mx,verified_at,is_do_not_send,source"
            assert [tuple(r) for r in admin.execute("SELECT "+cols+" FROM contacts WHERE customer_id=%s ORDER BY id COLLATE \"C\"",(customer_id,))]==[tuple(r) for r in local.execute("SELECT "+cols+" FROM contacts WHERE customer_id=? ORDER BY id",(customer_id,))];procurement_checks+=1
            assert tuple(admin.execute("SELECT name,role,verify_result,email_mx,is_do_not_send FROM contacts WHERE id='CON-PROC-HOLD'").fetchone())==(None,"sales","待核验",None,1);procurement_checks+=1
            assert tuple(admin.execute("SELECT name,role,verify_result FROM contacts WHERE id='CON-PROC-OLD'").fetchone())==("Existing Buyer","Procurement Manager","待核验");procurement_checks+=1
            assert not admin.execute("SELECT 1 FROM contacts WHERE email='invented@example.org'").fetchone();procurement_checks+=1
            for x in actual["created"]:
                assert tuple(admin.execute("SELECT verify_result,verified_at,email_mx FROM contacts WHERE id=%s",(x["id"],)).fetchone())==("待核验",None,None);procurement_checks+=1
            with patch.object(SHARED,"enabled",return_value=True),patch.object(PROCUREMENT,"enabled",return_value=True):
                context=CONTEXT.compact_context(admin,customer,repository=repo)
                assert context==CONTEXT.compact_context(local,customer);procurement_checks+=1
                assert context["known_contacts"][0]["contact_id"]=="CON-PROC-CARD" and context["known_contacts"][0]["original_card_route"];procurement_checks+=1
                assert context["prior_unopened_leads"][0]["may_create_outreach"] is False;procurement_checks+=1
                assert all(not c["current_affiliation_verified"] for c in context["known_contacts"]);procurement_checks+=1
                linked_customer=dict(repo.row("post_customer","CUS-0001"))
                linked_context=CONTEXT.compact_context(admin,linked_customer,repository=repo)
                assert linked_context==CONTEXT.compact_context(local,linked_customer);procurement_checks+=1
                assert linked_context["prior_prospect_contact_hints"];procurement_checks+=1
            assert before=={table:admin.execute("SELECT count(*) FROM "+table).fetchone()[0] for table in before};procurement_checks+=1
        local.commit()
        print(json.dumps({"procurement_context_persistence_checks":procurement_checks}),flush=True)
        import procurement_schedule_policy as SCHED
        import provider_efficiency_guard as EFF
        import temporary_delivery_policy as TEMP
        import lanjing_manual_info_followup as MANUAL_INFO
        import lanjing_manual_buyer_research as MANUAL_BUYER
        MANUAL_INFO.ensure_schema(local)
        MANUAL_BUYER.ensure_schema(local)
        audit_fields={r["name"] for r in local.execute("PRAGMA table_info(provider_call_audit)")}
        for column in ("receipt_source","receipt_id"):
            if column not in audit_fields:
                local.execute("ALTER TABLE provider_call_audit ADD COLUMN "+column+" TEXT")
        local.commit()
        schedule_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql",id_allocator=lambda t:admin.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0])
            cid="CUS-PROC-SYN"
            def both(sql,args=()):
                local.execute(sql,args)
                admin.execute(sql.replace("?","%s"),args)
            both("INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status) VALUES(?,?,?,?,?)",
                 ("EML-SCHED-SYN",cid,"info@example.org","sent","approved"))
            both("""INSERT INTO lanjing_manual_info_followup_requests(email_id,customer_id,requested_by,original_recipient,requested_at,deadline_date,mode,max_contacts,state,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",("EML-SCHED-SYN",cid,MS.ALEX_ID,"info@example.org",stamp,"2026-12-31","parallel",3,"research",stamp))
            SCHED.defer(local,cid,stamp,"queued",stamp)
            SCHED.defer(admin,cid,stamp,"queued",stamp,repository=repo)
            assert SCHED.manual_requests(local,stamp)==SCHED.manual_requests(admin,stamp,repository=repo);schedule_checks+=1
            assert SCHED.next_manual(local,stamp)["id"]==SCHED.next_manual(admin,stamp,repository=repo)["id"]==cid;schedule_checks+=1
            both("UPDATE lanjing_manual_info_followup_requests SET state='verifying' WHERE email_id=?",("EML-SCHED-SYN",))
            assert cid in SCHED.manual_requests(admin,stamp,repository=repo);schedule_checks+=1
            both("UPDATE crm_procurement_research SET attempt_count=8 WHERE customer_id=?",(cid,))
            SCHED.defer(local,cid,stamp,"daily_budget_exhausted",SCHED.next_day(stamp))
            SCHED.defer(admin,cid,stamp,"daily_budget_exhausted",SCHED.next_day(stamp),repository=repo)
            assert tuple(repo.row("procurement_row",cid))==tuple(local.execute("SELECT * FROM crm_procurement_research WHERE customer_id=?",(cid,)).fetchone());schedule_checks+=1
            assert repo.row("procurement_row",cid)["attempt_count"]==8;schedule_checks+=1
            assert SCHED.next_manual(admin,stamp,repository=repo) is None;schedule_checks+=1
            SCHED.defer(local,cid,stamp,"queued",stamp)
            SCHED.defer(admin,cid,stamp,"queued",stamp,repository=repo)
            both("INSERT INTO tasks(id,customer_id,status,note) VALUES(?,?,?,?)",("TSK-SCHED-SYN",cid,"open",TEMP.PAUSE_MARKER))
            assert TEMP.research_paused(admin,cid,repository=repo)==TEMP.research_paused(local,cid)==True;schedule_checks+=1
            assert SCHED.next_manual(admin,stamp,repository=repo) is None;schedule_checks+=1
            both("UPDATE tasks SET status='closed' WHERE id=?",("TSK-SCHED-SYN",))
            assert SCHED.next_manual(admin,stamp,repository=repo)["id"]==cid;schedule_checks+=1
            task="discover_procurement_contacts_v1"
            for i,(status,receipt,error) in enumerate((("completed","cached",None),("failed","deduplicated_no_call","uncertain result"),("completed","new_codex_execution",None))):
                both("""INSERT INTO provider_call_audit(id,customer_id,task_name,prompt_version,provider_mode,status,skill_routing_version,started_at,receipt_source,error)
                     VALUES(?,?,?,?,?,?,?,?,?,?)""",(f"PROC-AUD-{i}",cid,task,"fixture","fixture",status,"fixture",stamp,receipt,error))
            assert EFF.audit_rows(admin,since=stamp,task_name=task,repository=repo)==EFF.audit_rows(local,since=stamp,task_name=task);schedule_checks+=1
            assert SCHED.manual_requests(admin,stamp,repository=repo)==SCHED.manual_requests(local,stamp);schedule_checks+=1
            assert SCHED.next_manual(admin,stamp,repository=repo) is None;schedule_checks+=1
            customer=dict(repo.row("post_customer",cid))
            def finish(result,attempts,expected_status,expected_due,expected_count,manual=False):
                both("UPDATE crm_procurement_research SET status='deferred',attempt_count=? WHERE customer_id=?",(attempts,cid))
                assert PCR._start_research_record(local,customer,customer["name"],stamp)==PCR._start_research_record(admin,customer,customer["name"],stamp,repository=repo)==attempts
                with patch.object(PCR,"now_str",return_value=stamp),patch("email_ai_provider.quota_wait_state",return_value={"probe_after":"2026-12-02T12:00:00+08:00"}):
                    args=(customer,customer["name"],result,attempts,stamp,manual,{"reason":"daily_budget_exhausted"},{})
                    expected=PCR._persist_research_result(local,*args)
                    actual=PCR._persist_research_result(admin,*args,repository=repo)
                assert actual==expected and actual["action"]==expected_status,(actual,expected)
                pgr=repo.row("procurement_row",cid)
                sqr=local.execute("SELECT * FROM crm_procurement_research WHERE customer_id=?",(cid,)).fetchone()
                assert dict(pgr)==dict(sqr),(dict(pgr),dict(sqr))
                assert (pgr["status"],pgr["next_due_at"],pgr["attempt_count"])==(expected_status,expected_due,expected_count)
            for result,attempts,status,due,count in (
                ({"findings":[],"coverage":[],"ai_fallback_status":"completed"},0,"retry","2026-11-29 10:00:00",1),
                ({"findings":[],"coverage":[],"ai_fallback_status":"completed"},2,"done_no_buyer","2026-12-28 10:00:00",3),
                ({"findings":[],"coverage":[],"ai_fallback_status":"daily_budget_deferred"},0,"deferred","2026-11-29 00:00:00",1),
                ({"findings":[],"coverage":[],"ai_fallback_status":"provider_quota_wait"},0,"deferred","2026-12-02 12:00:00",0),
                ({"findings":[finding("New Buyer","newbuyer@example.org")],"coverage":[],"ai_fallback_status":"completed"},0,"done","2026-12-28 10:00:00",1),
            ):
                finish(result,attempts,status,due,count);schedule_checks+=4
            prior=dict(repo.row("procurement_row",cid))
            with admin.transaction(force_rollback=True):
                assert PCR._start_research_record(admin,customer,customer["name"],stamp,repository=repo)==prior["attempt_count"];schedule_checks+=1
                assert repo.row("procurement_row",cid)["status"]=="running";schedule_checks+=1
            assert dict(repo.row("procurement_row",cid))==prior;schedule_checks+=1
            before=admin.execute("SELECT count(*) FROM contacts").fetchone()[0]
            both("UPDATE customers SET name=? WHERE id=?",("Renamed Synthetic Polymer Ltd",cid))
            assert PCR._start_research_record(admin,customer,customer["name"],stamp,repository=repo) is None;schedule_checks+=1
            with patch.object(PCR,"now_str",return_value=stamp):
                args=(customer,customer["name"],{"findings":[finding("Uncommitted Buyer","uncommitted@example.org")]},0,stamp,False,{}, {})
                assert PCR._persist_research_result(admin,*args,repository=repo)==PCR._persist_research_result(local,*args);schedule_checks+=1
            assert repo.row("procurement_row",cid)["status"]=="superseded";schedule_checks+=1
            assert admin.execute("SELECT count(*) FROM contacts").fetchone()[0]==before;schedule_checks+=1
        local.commit()
        print(json.dumps({"procurement_schedule_result_checks":schedule_checks}),flush=True)
        import lanjing_generic_recipient_review as GENERIC
        import lanjing_qev_contact_recovery as RECOVERY
        GENERIC.ensure_schema(local)
        RECOVERY.ensure_schema(local)
        local.commit()
        selection_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql")
            # Existing rows in this disposable fixture are not candidates for
            # the selector cases below.
            both("UPDATE customers SET status='暂停' WHERE id IN (SELECT id FROM customers)")
            for cid,created in (("SELECT-A","2026-11-20 10:00:00"),("SELECT-B","2026-11-21 10:00:00")):
                both("""INSERT INTO customers(id,name,domain,status,owner_user_id,excluded,created_at)
                    VALUES(?,?,?,?,?,?,?)""",(cid,cid+" Synthetic",cid.lower()+".example","待背调",MS.ALEX_ID,0,created))
            def select(expected,**kw):
                flags=dict(receipt_column=True,stage_enabled=True,post_enabled=True,dependency_enabled=True)
                flags.update(kw)
                a=PCR._automatic_customer(admin,stamp,[MS.ALEX_ID],[MS.ALEX_ID],repository=repo,**flags)
                b=PCR._automatic_customer(local,stamp,[MS.ALEX_ID],[MS.ALEX_ID],**flags)
                assert (a["id"] if a else None)==(b["id"] if b else None)==expected,(a,b,expected)
            select("SELECT-B");selection_checks+=1
            for c,r in ((admin,repo),(local,None)):
                SCHED.defer(c,"SELECT-B",stamp,"future", "2026-12-01 00:00:00",repository=r)
            select("SELECT-A");selection_checks+=1
            both("UPDATE crm_procurement_research SET status='done_no_buyer',attempt_count=1,queries_json=? WHERE customer_id=?",
                 ("{invalid","SELECT-B"))
            select("SELECT-A");selection_checks+=1
            both("UPDATE crm_procurement_research SET queries_json=? WHERE customer_id=?",
                 (json.dumps([{"query":"Synthetic ., .","status":"off_topic_results_not_company_evidence"}]),"SELECT-B"))
            select("SELECT-B");selection_checks+=1
            both("UPDATE crm_procurement_research SET attempt_count=2 WHERE customer_id=?",("SELECT-B",))
            select("SELECT-A");selection_checks+=1
            both("""INSERT INTO lanjing_generic_prewrite_reviews(customer_id,recipient,started_at,deadline_date,state,updated_at)
                    VALUES(?,?,?,?,?,?)""",("SELECT-B","info@select-b.example","2026-11-27 10:00:00","2026-12-01","research",stamp))
            both("UPDATE crm_procurement_research SET status='deferred',updated_at=? WHERE customer_id=?",
                 ("2026-11-26 10:00:00","SELECT-B"))
            select("SELECT-B");selection_checks+=1
            both("INSERT INTO tasks(id,customer_id,status,note) VALUES(?,?,?,?)",("SELECT-HOLD","SELECT-B","open",TEMP.PAUSE_MARKER))
            select("SELECT-A");selection_checks+=1
            both("UPDATE tasks SET status='closed' WHERE id=?",("SELECT-HOLD",))
            both("UPDATE crm_procurement_research SET status='result_review' WHERE customer_id=?",("SELECT-B",))
            select("SELECT-A");selection_checks+=1
            both("UPDATE crm_procurement_research SET status='deferred',next_due_at=?,attempt_count=1 WHERE customer_id=?",(stamp,"SELECT-B"))
            both("""INSERT INTO crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,research_attempts_at_start,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",("SELECT-B",MS.ALEX_ID,"SYN-CON","invalid@select-b.example",stamp,"fixture","researching",0,stamp,stamp))
            assert PCR._urgent_recovery_customer(admin,stamp,repository=repo)["id"]==PCR._urgent_recovery_customer(local,stamp)["id"]=="SELECT-B";selection_checks+=1
            both("UPDATE crm_procurement_research SET attempt_count=3 WHERE customer_id=?",("SELECT-B",))
            assert PCR._urgent_recovery_customer(admin,stamp,repository=repo) is None and PCR._urgent_recovery_customer(local,stamp) is None;selection_checks+=1
            both("UPDATE crm_procurement_research SET status='result_review' WHERE customer_id=?",("SELECT-B",))
            select("SELECT-A",receipt_column=False,stage_enabled=False,post_enabled=False,dependency_enabled=False);selection_checks+=1
            # Shared original selection path. The fixture supplies only
            # automatic input values; no alternate scheduler or paid call.
            sqrepo=PromotionRepository(local,dialect="sqlite")
            def select_shared(expected,early):
                for c,r in ((admin,repo),(local,sqrepo)):
                    calls=[]
                    def inputs():
                        calls.append(True)
                        return dict(eligible=[MS.ALEX_ID],capacity_owners=[MS.ALEX_ID],
                            receipt_column="receipt_source" in {v[1] for v in r.rows("provider_audit_fields")},
                            stage_enabled=False,post_enabled=False,dependency_enabled=False)
                    selected=PCR._select_customer(c,stamp,repository=r,automatic_inputs=inputs)
                    assert selected["id"]==expected,(selected,expected)
                    assert len(calls)==(0 if early else 1)
                return 4
            selection_checks+=select_shared("SELECT-A",False)
            both("UPDATE crm_procurement_research SET status='deferred',attempt_count=1,next_due_at=? WHERE customer_id=?",(stamp,"SELECT-B"))
            selection_checks+=select_shared("SELECT-B",True)
            for c,r in ((admin,repo),(local,sqrepo)):
                SCHED.defer(c,"SELECT-A",stamp,"fixture_manual_due",stamp,repository=r)
            both("INSERT INTO email_outbox(id,customer_id,to_addr,status,approval_status) VALUES(?,?,?,?,?)",
                 ("EML-SELECT-MANUAL","SELECT-A","info@select-a.example","sent","approved"))
            both("""INSERT INTO lanjing_manual_info_followup_requests(email_id,customer_id,requested_by,original_recipient,requested_at,deadline_date,mode,max_contacts,state,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",("EML-SELECT-MANUAL","SELECT-A",MS.ALEX_ID,"info@select-a.example",stamp,"2026-12-31","parallel",3,"research",stamp))
            selection_checks+=select_shared("SELECT-A",True)
            both("UPDATE lanjing_manual_info_followup_requests SET state='closed' WHERE email_id=?",("EML-SELECT-MANUAL",))
            selection_checks+=select_shared("SELECT-B",True)
            both("UPDATE crm_procurement_research SET status='result_review' WHERE customer_id=?",("SELECT-B",))
            selection_checks+=select_shared("SELECT-A",False)
        local.commit()
        print(json.dumps({"procurement_selection_checks":selection_checks}),flush=True)
        import quickemailverification_service as QEV
        from qev_repository import QEVRepository
        QEV.ensure_schema(local)
        local.commit()
        qev_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            def compare_policy(addr,expected):
                a=QEV.attempt_policy(admin,addr,repository=repo)
                b=QEV.attempt_policy(local,addr)
                assert a==b and all(a[k]==v for k,v in expected.items()),(a,b,expected)
            compare_policy("not-attempted@qev.example",{"has_attempt":False,"retryable":False});qev_checks+=1
            for i,(name,status,result,reason,verdict) in enumerate((
                ("timeout","retry","retry","api_timeout",None),
                ("quota","retry","retry","http_402",None),
                ("lost","verifying","in_flight",None,None),
                ("invalid","blocked","blocked","rejected_email","invalid"),
                ("valid","verified","verified","accepted_email","valid"),
                ("limited","retry","retry","http_429",None),
            ),start=800001):
                addr=name+"@qev.example"
                both("INSERT INTO crm_qev_verifications(email,status,verdict,next_due_at,updated_at) VALUES(?,?,?,?,?)",(addr,status,verdict,None,stamp))
                both("INSERT INTO crm_qev_api_audit(id,email,requested_at,result,reason) VALUES(?,?,?,?,?)",(i,addr,stamp,result,reason))
                if result!="in_flight":
                    both("INSERT INTO crm_qev_api_evidence(audit_id,provider_verdict,technical_error,completed_at) VALUES(?,?,?,?)",(i,verdict,reason if result=="retry" else None,stamp))
                    assert dict(QEV._attempt_evidence(admin,i,repository=repo))==dict(QEV._attempt_evidence(local,i));qev_checks+=1
                compare_policy(addr,{"has_attempt":True,"retryable":result=="retry",
                    "technical_attempts":int(reason in QEV.TRANSIENT_REASONS)});qev_checks+=1
                a=QEV._gate_pending_decision(repo.query("verification",addr).fetchone(),QEV.attempt_policy(admin,addr,repository=repo),stamp)
                b=QEV._gate_pending_decision(QEVRepository(local).query("verification",addr).fetchone(),QEV.attempt_policy(local,addr),stamp)
                assert a==b and not a["allowed"];qev_checks+=1
            assert QEV._provider_pause(admin,stamp,repository=repo)==QEV._provider_pause(local,stamp)=="2026-11-29 00:05:00";qev_checks+=1
            assert QEV._provider_pause(admin,"2026-11-30 00:00:00",repository=repo) is None;qev_checks+=1
            for addr in ("not-attempted@qev.example","newbuyer@example.org","held@example.org"):
                assert QEV._current_retry_relevant(admin,addr,repository=repo)==QEV._current_retry_relevant(local,addr);qev_checks+=1
            # DNS results supplied by deterministic fixtures, not external lookups.
            from datetime import datetime
            moment=datetime.fromisoformat(stamp)
            def mx_pair(addr,answer,expected,expected_hits):
                seen=[]
                def resolver(email):
                    seen.append(email)
                    return answer
                with patch.object(QEV,"_now",return_value=moment):
                    assert QEV._mx_before_api(admin,addr,resolver=resolver,repository=repo)==QEV._mx_before_api(local,addr,resolver=resolver)==expected
                assert len(seen)==expected_hits
            mx_pair("a@mx-good.example",("ok",2),"ok",2);qev_checks+=1
            mx_pair("b@mx-good.example",("none",0),"ok",0);qev_checks+=1
            mx_pair("a@mx-none.example",("none",0),"none",2);qev_checks+=1
            mx_pair("a@mx-zero.example",("ok",0),"error",2);qev_checks+=1
            assert [tuple(r) for r in admin.execute("SELECT domain,mx_status,record_count,checked_at,valid_until FROM crm_qev_mx_domains ORDER BY domain")]==[tuple(r) for r in local.execute("SELECT domain,mx_status,record_count,checked_at,valid_until FROM crm_qev_mx_domains ORDER BY domain")];qev_checks+=1
            assert [tuple(r) for r in admin.execute("SELECT email,domain,mx_status,source,provider_skipped FROM crm_qev_mx_audit ORDER BY id")]==[tuple(r) for r in local.execute("SELECT email,domain,mx_status,source,provider_skipped FROM crm_qev_mx_audit ORDER BY id")];qev_checks+=1
            assert QEV._attempt_evidence(admin,999999,repository=repo) is None;qev_checks+=1
        local.commit()
        print(json.dumps({"qev_cache_audit_checks":qev_checks}),flush=True)
        qev_write_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            current="2026-11-30 10:00:00"
            stale="2026-11-30 09:45:00"
            for name,status,updated,due in (
                ("fresh","queued",stale,current),
                ("dns-crash","mx_checking","2026-11-30 09:30:00",None),
                ("dns-live","mx_checking",current,None),
                ("future","retry",stale,"2026-12-01 00:00:00"),
                ("uncertain-call","verifying",stale,None),
            ):
                addr=name+"@worker.example"
                both("INSERT INTO crm_qev_verifications(email,status,updated_at,next_due_at) VALUES(?,?,?,?)",(addr,status,updated,due))
                a=QEV._select_due(admin,current,stale,addr,repository=repo)
                b=QEV._select_due(local,current,stale,addr)
                assert (dict(a) if a else None)==(dict(b) if b else None);qev_write_checks+=1
                assert bool(a)==(name in {"fresh","dns-crash"});qev_write_checks+=1
            for n,verdict in enumerate(("valid","invalid","unknown","timeout")):
                addr=f"result-{n}@worker.example"
                both("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(?,?,?)",(addr,"queued",stale))
                for r in (repo,sqrepo):r.query("mx_claim",current,addr)
                pg_id=QEV._persist_api_reservation(admin,addr,current,repository=repo)
                sq_id=QEV._persist_api_reservation(local,addr,current)
                assert repo.query("verification",addr).fetchone()["status"]=="verifying";qev_write_checks+=1
                assert repo.query("verification",addr).fetchone()["attempts"]==1;qev_write_checks+=1
                assert QEV._select_due(admin,current,stale,addr,repository=repo) is None;qev_write_checks+=1
                if verdict=="timeout":
                    status,reason,evidence="retry","api_timeout",None
                else:
                    status,reason,evidence=QEV._interpret({"success":True,"email":addr,"result":verdict,"safe_to_send":True,"accept_all":False,"disposable":False,"role":False,"reason":"fixture"},addr)
                with patch.object(QEV,"_now",return_value=datetime.fromisoformat(current)):
                    QEV._persist_api_result(admin,addr,pg_id,status,reason,evidence,200 if evidence else None,{"technical_attempts":0},repository=repo)
                    QEV._persist_api_result(local,addr,sq_id,status,reason,evidence,200 if evidence else None,{"technical_attempts":0})
                assert dict(repo.query("verification",addr).fetchone())==dict(sqrepo.query("verification",addr).fetchone());qev_write_checks+=1
                assert dict(QEV._attempt_evidence(admin,pg_id,repository=repo))==dict(QEV._attempt_evidence(local,sq_id));qev_write_checks+=1
                assert QEV.attempt_policy(admin,addr,repository=repo)==QEV.attempt_policy(local,addr);qev_write_checks+=1
                assert tuple(admin.execute("SELECT email,result,reason,status_code FROM crm_qev_api_audit WHERE id=%s",(pg_id,)).fetchone())==tuple(local.execute("SELECT email,result,reason,status_code FROM crm_qev_api_audit WHERE id=?",(sq_id,)).fetchone());qev_write_checks+=1
            addr="fresh@worker.example"
            before=dict(repo.query("verification",addr).fetchone())
            count=repo.query("daily_used",current[:10]+" 00:00:00").fetchone()[0]
            with admin.transaction(force_rollback=True):
                repo.query("mx_claim",current,addr)
                QEV._persist_api_reservation(admin,addr,current,repository=repo)
                assert repo.query("daily_used",current[:10]+" 00:00:00").fetchone()[0]==count+1;qev_write_checks+=1
            assert dict(repo.query("verification",addr).fetchone())==before;qev_write_checks+=1
            assert repo.query("daily_used",current[:10]+" 00:00:00").fetchone()[0]==count;qev_write_checks+=1
        local.commit()
        print(json.dumps({"qev_worker_write_checks":qev_write_checks}),flush=True)
        import qev_delivery_policy as QDEL
        qev_read_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            for stamp_read in ("2026-11-28 11:00:00","2026-11-30 11:00:00","2026-12-01 11:00:00"):
                with patch.object(QEV,"_now",return_value=datetime.fromisoformat(stamp_read)):
                    assert QEV._verification_statistics(admin,repository=repo)==QEV._verification_statistics(local);qev_read_checks+=1
            tables={r[0] for r in repo.query("badge_tables")}
            assert tables=={r[0] for r in sqrepo.query("badge_tables")};qev_read_checks+=1
            for addr in ("result-0@worker.example","result-1@worker.example","result-2@worker.example","result-3@worker.example","lost@qev.example","a@mx-good.example","not-present@worker.example"):
                a=repo.query("badge_row",addr).fetchone()
                b=sqrepo.query("badge_row",addr).fetchone()
                assert (dict(a) if a else None)==(dict(b) if b else None);qev_read_checks+=1
                if a:
                    for limit in (1,8):
                        assert QEV._verification_history(admin,a,addr,tables,current,limit,repository=repo)==QEV._verification_history(local,b,addr,tables,current,limit);qev_read_checks+=1
            assert [tuple(r) for r in repo.query("badge_mx","a@mx-good.example",8)]==[tuple(r) for r in sqrepo.query("badge_mx","a@mx-good.example",8)];qev_read_checks+=1
            assert QDEL.outcome_stats(admin,repository=repo)==QDEL.outcome_stats(local);qev_read_checks+=1
            # Read-only candidate selection, not a gate bypass or an enqueue.
            assert {r[0] for r in repo.query("seed_tables")}=={r[0] for r in sqrepo.query("seed_tables")};qev_read_checks+=1
            assert {r[0] for r in repo.query("seed_addresses",50)}=={r[0] for r in sqrepo.query("seed_addresses",50)};qev_read_checks+=1
            assert dict(repo.query("seed_before","result-0@worker.example").fetchone())==dict(sqrepo.query("seed_before","result-0@worker.example").fetchone());qev_read_checks+=1
        print(json.dumps({"qev_read_projection_checks":qev_read_checks}),flush=True)
        import lanjing_qev_contact_recovery as REC
        import notification_service as NOTICE
        REC.ensure_schema(local)
        local.commit()
        recovery_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            for cid,excluded in (("REC-A",0),("REC-B",1)):
                both("INSERT INTO customers(id,name,domain,status,owner_user_id,excluded) VALUES(?,?,?,?,?,?)",(cid,cid+" Synthetic","recovery.example","待背调",MS.ALEX_ID,excluded))
                both("INSERT INTO contacts(id,customer_id,email,name,is_do_not_send) VALUES(?,?,?,?,?)",("CON-"+cid,cid,"result-1@worker.example","Synthetic Buyer",0))
            with patch.object(REC,"nowstr",return_value=current),patch.object(NOTICE,"now_str",return_value=current):
                assert REC.backfill_invalid(admin,repository=repo)==REC.backfill_invalid(local)=={"created":2,"matched":2,"sent":False,"approved":False,"provider_called":False};recovery_checks+=1
                assert REC.backfill_invalid(admin,repository=repo)==REC.backfill_invalid(local)=={"created":0,"matched":2,"sent":False,"approved":False,"provider_called":False};recovery_checks+=1
                def compare_snapshot(cid):
                    a=REC.customer_snapshot(admin,cid,repository=repo)
                    b=REC.customer_snapshot(local,cid)
                    # Surrogate IDs differ after isolated prior inserts.
                    assert [{k:v for k,v in x.items() if k!="id"} for x in a]==[{k:v for k,v in x.items() if k!="id"} for x in b]
                    return a[0],b[0]
                a,b=compare_snapshot("REC-A");recovery_checks+=1
                assert a["state"]=="pending" and len(a["history"])==1;recovery_checks+=1
                c,d=compare_snapshot("REC-B");recovery_checks+=1
                assert c["state"]=="needs_human" and c["next_worker_at"] is None;recovery_checks+=1
                assert admin.execute("SELECT is_do_not_send FROM contacts WHERE id='CON-REC-A'").fetchone()[0]==0;recovery_checks+=1
                assert admin.execute("SELECT count(*) FROM crm_notifications WHERE dedupe_key=%s",(f"qev-contact-recovery:{c['id']}",)).fetchone()[0]==1;recovery_checks+=1
                for r,job,dbconn in ((repo,a,admin),(None,b,local)):
                    REC._transition(dbconn,job,"checking_alternatives","checking_current_contact_candidates",repository=r)
                a,b=compare_snapshot("REC-A");recovery_checks+=1
                assert a["state"]=="checking_alternatives" and len(a["history"])==2;recovery_checks+=1
                for r,job,dbconn in ((repo,a,admin),(None,b,local)):
                    REC._transition(dbconn,job,"needs_human","fixture_review",repository=r)
                a,b=compare_snapshot("REC-A");recovery_checks+=1
                assert len(a["history"])==3;recovery_checks+=1
                for r,job,dbconn in ((repo,a,admin),(None,b,local)):
                    REC._transition(dbconn,job,"completed","fixture_review_completed",repository=r)
                a,b=compare_snapshot("REC-A");recovery_checks+=1
                assert a["state"]=="completed" and len(a["history"])==4;recovery_checks+=1
                assert admin.execute("SELECT is_resolved FROM crm_notifications WHERE dedupe_key=%s",(f"qev-contact-recovery:{a['id']}",)).fetchone()[0]==1;recovery_checks+=1
                try:REC._transition(admin,{**a,"state":"pending"},"checking_alternatives","stale_fixture",repository=repo)
                except RuntimeError as exc:assert str(exc)=="recovery_claim_changed";recovery_checks+=1
                else:raise AssertionError("Stale recovery state must fail")
                assert REC.customer_snapshot(admin,"REC-A",repository=repo)==[a];recovery_checks+=1
                assert REC._hard_bounced(admin,"unseen@recovery.example",repository=repo)==REC._hard_bounced(local,"unseen@recovery.example");recovery_checks+=1
                assert REC._research_state(admin,"SELECT-B",repository=repo)==REC._research_state(local,"SELECT-B");recovery_checks+=1
                assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id IN ('REC-A','REC-B')").fetchone()[0]==0;recovery_checks+=1
        local.commit()
        print(json.dumps({"qev_recovery_database_checks":recovery_checks}),flush=True)
        import email_ai_provider as AIP
        import provider_context_monitor as MON
        from provider_audit_repository import ProviderAuditRepository
        provider_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=ProviderAuditRepository(admin,dialect="postgresql")
            sqrepo=ProviderAuditRepository(local)
            for i,source in enumerate(("new_codex_execution","cached","deduplicated_no_call","new_http_execution")):
                meta={"audit_id":f"PCA-FIXTURE-{i}","task_name":"fixture_provider_audit",
                    "prompt_version":"fixture-v1","provider_mode":"fixture","model":"fixture-model",
                    "refs":{"customer_id":"REC-A","prospect_candidate_id":"manual-promotion","crm_task_id":"TSK-FIXTURE"},
                    "skill_routing":{"version":"fixture","jev_routing":{"scope":"fixture scope"}},
                    "research_activity":{"web_calls":2,"local_commands":1,"status":"completed","raw_prompt":"fixture-not-persisted"},
                    "skills_loaded":["fixture-skill"],"skill_manifests":[{"name":"fixture-skill","bytes":10}],
                    "receipt_source":source,"receipt_id":f"receipt-{i}",
                    "started_at":f"2026-12-03 10:0{i}:00","finished_at":f"2026-12-03 10:0{i}:01",
                    "context_metrics":{"total_input_bytes":100+i,"skill_excerpt_bytes":10,"context_json_bytes":20,
                                       "warnings":["fixture_warning"],"largest_context_components":{"fixture":20}}}
                status="completed" if i!=2 else "deduplicated_no_call"
                AIP._write_provider_audit(admin,meta,status=status,repository=repo)
                AIP._write_provider_audit(local,meta,status=status)
                key=meta["audit_id"]
                assert dict(admin.execute("SELECT * FROM provider_call_audit WHERE id=%s",(key,)).fetchone())==dict(local.execute("SELECT * FROM provider_call_audit WHERE id=?",(key,)).fetchone());provider_checks+=1
                activity=json.loads(admin.execute("SELECT skill_routing_json FROM provider_call_audit WHERE id=%s",(key,)).fetchone()[0])["observed_research_activity"]
                assert activity=={"web_calls":2,"local_commands":1,"opened_originals":None,"source_attempts":None,"status":"completed"};provider_checks+=1
                assert dict(admin.execute("SELECT * FROM provider_prompt_context_audit WHERE audit_id=%s",(key,)).fetchone())==dict(local.execute("SELECT * FROM provider_prompt_context_audit WHERE audit_id=?",(key,)).fetchone());provider_checks+=1
                meta["context_metrics"]["total_input_bytes"]+=10
                AIP._write_provider_audit(admin,meta,status=status,repository=repo)
                AIP._write_provider_audit(local,meta,status=status)
                assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE id=%s",(key,)).fetchone()[0]==1;provider_checks+=1
                assert admin.execute("SELECT input_bytes FROM provider_prompt_context_audit WHERE audit_id=%s",(key,)).fetchone()[0]==110+i;provider_checks+=1
            assert AIP._recent_provider_audits(admin,4,repository=repo)==AIP._recent_provider_audits(local,4);provider_checks+=1
            assert MON.aggregate(admin,since="2026-12-03",repository=repo)==MON.aggregate(local,since="2026-12-03");provider_checks+=1
            assert EFF.audit_rows(admin,since="2026-12-03",repository=repo)==EFF.audit_rows(local,since="2026-12-03");provider_checks+=1
            with admin.transaction(force_rollback=True):
                AIP._write_provider_audit(admin,{**meta,"audit_id":"PCA-ROLLBACK-FIXTURE"},status="failed",error="fixture error",repository=repo)
                assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE id='PCA-ROLLBACK-FIXTURE'").fetchone()[0]==1;provider_checks+=1
            assert not admin.execute("SELECT 1 FROM provider_call_audit WHERE id='PCA-ROLLBACK-FIXTURE'").fetchone();provider_checks+=1
            assert not admin.execute("SELECT 1 FROM provider_prompt_context_audit WHERE audit_id='PCA-ROLLBACK-FIXTURE'").fetchone();provider_checks+=1
        local.commit()
        print(json.dumps({"provider_audit_database_checks":provider_checks}),flush=True)
        import acquisition_provider_outcome as OUTCOME
        import acquisition_provider_monitor as HEALTH
        import provider_quota_history_audit as HISTORY
        import qg07_ai_review as QG07
        local.execute(QG07.DDL)
        local.commit()
        provider_report_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=ProviderAuditRepository(admin,dialect="postgresql")
            def audit_fixture(rid,started,status,candidate,source=None,customer=None,task=None,error=None):
                args=(rid,OUTCOME.TASK,"fixture","fixture",status,candidate,customer,task,
                      "fixture",started,started,started,source,error)
                both("""INSERT INTO provider_call_audit(id,task_name,prompt_version,provider_mode,status,
                    prospect_candidate_id,customer_id,crm_task_id,skill_routing_version,started_at,finished_at,created_at,receipt_source,error)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",args)
            def triage_fixture(rid,started,candidate="manual-promotion",grounded=True,attributed=True):
                both("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,raw_text,metadata_json,created_at)
                    VALUES(?,?,?,?,?,?,?)""",("REPORT-"+rid,candidate,"provider_triage","https://manual-promotion.example/products",
                        json.dumps({"decision":"relevant_buyer","evidence_refs":[{"source_url":"https://manual-promotion.example/products","excerpt":"Synthetic polymer products"}] if grounded else []}),
                        json.dumps({"provider_audit_id":rid} if attributed else {}),started))
            def compare(at):
                when=datetime.fromisoformat(at)
                actual=OUTCOME.report(admin,as_of=when,repository=repo)
                assert actual==OUTCOME.report(local,as_of=when)
                assert HEALTH.report(admin,as_of=when,repository=repo)==HEALTH.report(local,as_of=when)
                assert HISTORY.report(admin,at[:10],repository=repo)==HISTORY.report(local,at[:10])
                return actual
            at="2026-12-04 10:00:00"
            for i in range(8):
                audit_fixture(f"PCA-REPORT-LOW-{i}",at,"failed","manual-promotion")
            a=compare(at);provider_report_checks+=3
            assert a["classification_calls_today"]==8 and a["quality_circuit_tripped"];provider_report_checks+=1
            at="2026-12-05 10:00:00"
            for i in range(8):
                rid=f"PCA-REPORT-GOOD-{i}"
                audit_fixture(rid,at,"completed","manual-promotion","new_codex_execution")
                triage_fixture(rid,at)
            audit_fixture("PCA-REPORT-RETAINED",at,"completed",None,customer="REC-A")
            audit_fixture("PCA-REPORT-TASK",at,"completed",None,task="TSK-FIXTURE")
            audit_fixture("PCA-REPORT-LEGACY",at,"completed",None)
            audit_fixture("PCA-REPORT-MISMATCH",at,"completed","manual-promotion")
            triage_fixture("PCA-REPORT-MISMATCH",at,candidate="automatic-promotion")
            triage_fixture("LEGACY",at,attributed=False)
            audit_fixture("PCA-REPORT-CACHED",at,"completed","manual-promotion","cached")
            audit_fixture("PCA-REPORT-QUOTA",at,"failed","manual-promotion",error="quota exhausted")
            a=compare(at);provider_report_checks+=3
            assert a["linked_grounded_today"]==8 and not a["quality_circuit_tripped"];provider_report_checks+=1
            assert a["retained_customer_classification_calls_today"]==1 and a["other_task_classification_calls_today"]==1;provider_report_checks+=1
            assert a["historical_unlinked_calls_today"]==2 and a["attributed_calls_missing_result_today"]==1;provider_report_checks+=1
            assert a["cost_usd"] is None and a["token_usage"] is None;provider_report_checks+=1
            before=admin.execute("SELECT count(*) FROM provider_call_audit").fetchone()[0]
            compare("2026-12-06 10:00:00");provider_report_checks+=3
            assert admin.execute("SELECT count(*) FROM provider_call_audit").fetchone()[0]==before;provider_report_checks+=1
        local.commit()
        print(json.dumps({"provider_reporting_database_checks":provider_report_checks}),flush=True)
        import account_limit_config as LIMIT
        import lanjing_procurement_contact_research_service as RESEARCH
        import tempfile
        budget_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=ProviderAuditRepository(admin,dialect="postgresql")
            day="2026-12-07"
            owner="usr_budget_fixture"
            both("INSERT INTO crm_users(id,username,display_name,role,status) VALUES(?,?,?,?,?)",(owner,"budget_fixture","Budget Fixture","sales","active"))
            both("UPDATE customers SET owner_user_id=? WHERE id=?",(owner,"REC-B"))
            for i,(cid,recorded,status,source) in enumerate((
                ("REC-B",None,"completed","new_http_execution"),
                ("REC-B",None,"completed","new_codex_execution"),
                ("REC-B",MS.ALEX_ID,"result_uncertain",None),
                ("REC-A",owner,"completed","cached"),
                ("REC-A",MS.ALEX_ID,"deduplicated_no_call","deduplicated_no_call"),
                (None,None,"completed",None),
            )):
                both("""INSERT INTO provider_call_audit(id,task_name,prompt_version,provider_mode,status,
                    customer_id,skill_routing_version,skill_routing_json,started_at,receipt_source)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",(f"PCA-BUDGET-{i}","discover_procurement_contacts_v1","fixture","fixture",status,cid,"fixture",
                        json.dumps({"procurement_budget_owner":recorded} if recorded else {}),day+" 09:00:00",source))
            usage=RESEARCH.provider_research_usage(admin,day,repository=repo)
            assert usage==RESEARCH.provider_research_usage(local,day);budget_checks+=1
            assert usage["company"]["new_or_uncertain_calls"]==4;budget_checks+=1
            assert usage["company"]["proven_receipt_reuses"]==2;budget_checks+=1
            assert usage["owners"][owner]["new_or_uncertain_calls"]==2 and usage["owners"][owner]["legacy_current_owner_estimate"]==2;budget_checks+=1
            assert usage["owners"][MS.ALEX_ID]["new_or_uncertain_calls"]==1;budget_checks+=1
            assert usage["owners"][owner]["proven_receipt_reuses"]==1;budget_checks+=1
            assert RESEARCH.provider_research_usage(admin,day,attribute=False,repository=repo)==RESEARCH.provider_research_usage(local,day,attribute=False);budget_checks+=1
            assert LIMIT.owner_for_customer(admin,"REC-B",repository=repo)==LIMIT.owner_for_customer(local,"REC-B")==owner;budget_checks+=1
            assert LIMIT.active_owner(admin,owner,repository=repo)==LIMIT.active_owner(local,owner)==True;budget_checks+=1
            assert LIMIT.active_owner(admin,"missing-owner",repository=repo)==LIMIT.active_owner(local,"missing-owner")==False;budget_checks+=1
            assert next(x for x in LIMIT.accounts(admin,repository=repo) if x["id"]==owner)==next(x for x in LIMIT.accounts(local) if x["id"]==owner);budget_checks+=1
            # The live configuration store/connection factory is not enabled.
            # Both engines use the original configuration reader against a
            # disposable synthetic file for query/decision parity only.
            with tempfile.TemporaryDirectory(prefix="crm-budget-fixture-") as folder:
                config_path=Path(folder)/"crm_account_limits.json"
                with patch.object(LIMIT,"path",return_value=config_path):
                    caps={"email":25,"whatsapp":8,"procurement_daily":2,"prospect_daily":50}
                    LIMIT.update(local,MS.ALEX_ID,"per_account",caps)
                    def compare_budget(uid,expected,eligible):
                        # Isolated ledger calculation fixture. The production-shaped
                        # entry now requires the existing role-scoped PG config store.
                        a=RESEARCH._provider_research_budget_from_config(admin,day,owner_user_id=uid,
                            usage_breakdown=False,repository=repo,configuration=RESEARCH._procurement_budget_config(local))
                        b=RESEARCH._provider_research_budget(local,day,owner_user_id=uid)
                        assert a==b and a["new_or_uncertain_calls"]==expected and a["eligible"]==eligible,(a,b)
                    compare_budget(owner,2,False);budget_checks+=1
                    compare_budget(MS.ALEX_ID,1,True);budget_checks+=1
                    compare_budget("missing-owner",0,False);budget_checks+=1
                    def selected_owners():
                        config=RESEARCH._procurement_budget_config(local)
                        a=RESEARCH._selection_eligible_owners(per_owner=config[1],
                            accounts=lambda:LIMIT.accounts(admin,repository=repo),
                            budget_for_owner=lambda uid:RESEARCH._provider_research_budget_from_config(admin,day,owner_user_id=uid,
                                usage_breakdown=False,repository=repo,configuration=config))
                        b=RESEARCH._selection_eligible_owners(per_owner=config[1],
                            accounts=lambda:LIMIT.accounts(local),
                            budget_for_owner=lambda uid:RESEARCH._provider_research_budget(local,day,owner_user_id=uid))
                        assert a==b
                        return a
                    selected=selected_owners()
                    assert MS.ALEX_ID in selected and owner not in selected;budget_checks+=1
                    LIMIT.update(local,MS.ALEX_ID,"per_account",{**caps,"procurement_daily":0})
                    assert selected_owners()==[];budget_checks+=1
                    LIMIT.update(local,MS.ALEX_ID,"company",caps)
                    assert selected_owners()==[];budget_checks+=1
                    def unexpected():
                        raise AssertionError("Company scope must not read owner roster")
                    assert RESEARCH._selection_eligible_owners(per_owner=False,accounts=unexpected,
                        budget_for_owner=lambda uid:unexpected())==[];budget_checks+=1
                    compare_budget(owner,4,False);budget_checks+=1
                    compare_budget(MS.ALEX_ID,4,False);budget_checks+=1
                    LIMIT.update(local,MS.ALEX_ID,"company",{**caps,"procurement_daily":5})
                    compare_budget(MS.ALEX_ID,4,True);budget_checks+=1
                    compare_budget(None,4,True);budget_checks+=1
            assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE id LIKE 'PCA-BUDGET-%'").fetchone()[0]==6;budget_checks+=1
        local.commit()
        print(json.dumps({"provider_owner_budget_checks":budget_checks}),flush=True)
        import ai_mail_validation_log as VALIDATION
        yield_checks=0
        EFF.ensure_tables(local)
        local.commit()
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=ProviderAuditRepository(admin,dialect="postgresql")
            cid="REC-A"
            task="generate_initial_outreach_v1"
            def compare_attempt(digest,at,expected):
                assert EFF.can_attempt(admin,cid,digest,now=at,repository=repo)==EFF.can_attempt(local,cid,digest,now=at)==expected
            def mark_pair(digest,outcome,at,reason=None):
                with patch.object(VALIDATION,"production_enabled",return_value=False):
                    EFF.mark(admin,cid,digest,outcome,now=at,reason=reason,repository=repo)
                    EFF.mark(local,cid,digest,outcome,now=at,reason=reason)
                a=admin.execute("SELECT * FROM provider_copy_yield WHERE customer_id=%s AND task_name=%s",(cid,task)).fetchone()
                b=local.execute("SELECT * FROM provider_copy_yield WHERE customer_id=? AND task_name=?",(cid,task)).fetchone()
                assert dict(a)==dict(b)
                return dict(a)
            compare_attempt("fixture-hash-a","2026-12-08 09:00:00",True);yield_checks+=1
            a=mark_pair("fixture-hash-a","provider_error","2026-12-08 09:00:00");yield_checks+=1
            assert a["attempt_count"]==1 and a["next_retry_at"]=="2026-12-08 09:30:00";yield_checks+=1
            compare_attempt("fixture-hash-a","2026-12-08 09:29:59",False);yield_checks+=1
            compare_attempt("fixture-hash-a","2026-12-08 09:30:00",True);yield_checks+=1
            a=mark_pair("fixture-hash-a","provider_copy_rejected","2026-12-08 10:00:00","fixture rejection");yield_checks+=1
            assert a["rejected_count"]==1 and a["attempt_count"]==2;yield_checks+=1
            compare_attempt("fixture-hash-a","2026-12-09 10:00:00",False);yield_checks+=1
            compare_attempt("fixture-hash-b","2026-12-08 10:01:00",True);yield_checks+=1
            a=mark_pair("fixture-hash-b","draft_created","2026-12-08 10:01:00");yield_checks+=1
            assert a["attempt_count"]==3 and a["rejected_count"]==0 and a["accepted_count"]==1 and a["drafted_count"]==1;yield_checks+=1
            before=a
            for outcome in EFF.NEUTRAL_OUTCOMES:
                assert mark_pair("fixture-hash-b",outcome,"2026-12-08 10:02:00")==before;yield_checks+=1
            with admin.transaction(force_rollback=True):
                EFF.mark(admin,cid,"fixture-hash-b","provider_unavailable",now="2026-12-08 10:03:00",repository=repo)
                assert repo.copy_counters(cid,task)["attempt_count"]==4;yield_checks+=1
            assert dict(admin.execute("SELECT * FROM provider_copy_yield WHERE customer_id=%s AND task_name=%s",(cid,task)).fetchone())==before;yield_checks+=1
            both("""INSERT INTO provider_call_audit(id,task_name,prompt_version,provider_mode,status,customer_id,skill_routing_version,started_at)
                     VALUES(?,?,?,?,?,?,?,?)""",("PCA-YIELD-SYN",task,"fixture","fixture","completed",cid,"fixture","2026-12-08 10:00:00"))
            assert EFF.summary(admin,since="2026-12-08",repository=repo)==EFF.summary(local,since="2026-12-08");yield_checks+=1
        local.commit()
        print(json.dumps({"provider_copy_yield_checks":yield_checks}),flush=True)
        import prospect_research_continuity as CONT
        continuity_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=ProviderAuditRepository(admin,dialect="postgresql")
            day="2026-12-10"
            def event(cid,state="contacts",status="waiting",**extra):
                return {"item":{"source_ref":cid,"state":state,"research_budget_day":day}, "status":status,**extra}
            def seed(rid,actor,status,payload,stamp=None):
                both("INSERT INTO agent_work_runs(id,actor,status,started_at,requested_limit,result_json) VALUES(?,?,?,?,?,?)",
                    (rid,actor,status,stamp or day+" 09:00:00",3,payload if isinstance(payload,str) else json.dumps(payload)))
            seed("AWR-CONT-01","daily_acquisition","completed",{"results":[
                event("manual-promotion",research={"action":"research_contacts","accepted_contact_ids":["synthetic"]},status="researched"),
                event("automatic-promotion",status="error"),
                event("CACHE",research={"action":"cached_company_contact_verified","website_requests":0,"created_outbox":False}),
                event("SKIP",inventory_skipped=True),
                event("TRIAGE",state="review_triage",triage={"action":"deferred","outcome":"provider_retry"}),
                event("OTHER",state="provider_retry"),
                event("BLOCKED",research_budget_blocked=True),
            ]})
            seed("AWR-CONT-02","agent","failed",{"prospect_budget_ledger":True,"results":[event("manual-promotion")]})
            seed("AWR-CONT-03","agent","failed",{"prospect_budget_ledger":"1","results":[event("STRING-EXCLUDED")]})
            seed("AWR-CONT-04","agent","failed","{invalid")
            seed("AWR-CONT-05","daily_acquisition","completed","{invalid")
            seed("AWR-CONT-06","agent","completed",{"results":[event("UNMARKED")]})
            seed("AWR-CONT-07","daily_acquisition","running",{"results":[]})
            def compare(day,configuration):
                a=CONT._budget_snapshot(admin,day=day,timezone="Asia/Shanghai",hard_cap=50,repository=repo,configuration=configuration)
                b=CONT._budget_snapshot(local,day=day,timezone="Asia/Shanghai",hard_cap=50,repository=ProviderAuditRepository(local),configuration=configuration)
                assert a==b,(a,b)
                return a
            a=compare(day,(None,[]));continuity_checks+=1
            assert a["chargeable_research_events"]==4 and a["proven_no_call_events"]==2;continuity_checks+=1
            assert a["repeated_selection_events"]==1 and a["triage_event_spend"]==1;continuity_checks+=1
            assert a["latest_error_candidates"]==1 and a["productive_candidates_in_event_ledger"]==1;continuity_checks+=1
            assert compare("2026-12-11",(None,[]))["chargeable_research_events"]==0;continuity_checks+=1
            caps={"email":25,"whatsapp":8,"procurement_daily":12,"prospect_daily":3}
            cfg={"defaults":caps,"modes":{k:"per_account" for k in caps}}
            configuration=(cfg,[MS.ALEX_ID,"usr_budget_fixture"])
            a=compare(day,configuration);continuity_checks+=1
            assert sum(a["owner_usage"].values())==4 and a["historical_owner_estimates"]==4;continuity_checks+=1
            assert a["remaining_slots"]==2;continuity_checks+=1
            cfg["modes"]["prospect_daily"]="company"
            assert compare(day,configuration)["remaining_slots"]==0;continuity_checks+=1
            cfg["modes"]["prospect_daily"]="per_account"
            item={"source_ref":"manual-promotion","state":"contacts"}
            assert CONT.assign_budget_owner(admin,item,a,repository=repo)==CONT.assign_budget_owner(local,item,a);continuity_checks+=1
            # Check the original append after admission only, not a complete
            # cross-worker budget reservation. Both databases are disposable.
            item={**item,"research_budget_owner":MS.ALEX_ID,"research_budget_day":day}
            for dbconn,r in ((admin,repo),(local,None)):
                CONT._persist_reservation(dbconn,"AWR-CONT-07",item,repository=r)
            assert compare(day,configuration)["chargeable_research_events"]==5;continuity_checks+=1
            with admin.transaction(force_rollback=True):
                CONT._persist_reservation(admin,"AWR-CONT-07",item,repository=repo)
                assert CONT._budget_snapshot(admin,day=day,timezone="Asia/Shanghai",hard_cap=50,repository=repo,configuration=configuration)["chargeable_research_events"]==6;continuity_checks+=1
            assert compare(day,configuration)["chargeable_research_events"]==5;continuity_checks+=1
            for dbconn,r in ((admin,repo),(local,None)):
                try:CONT._persist_reservation(dbconn,"AWR-CONT-01",item,repository=r)
                except RuntimeError as exc:assert str(exc)=="research run is not active";continuity_checks+=1
                else:raise AssertionError("Completed run accepted reservation")
        local.commit()
        print(json.dumps({"prospect_continuity_budget_checks":continuity_checks}),flush=True)
        import daily_acquisition_service as DAS
        from daily_acquisition_repository import DailyAcquisitionRepository
        daily_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=DailyAcquisitionRepository(admin,dialect="postgresql")
            day="2026-12-12"
            stamp_day=day+" 09:00:00"
            for key,value in ((DAS.SETTING_KEY,{"daily_research_hard_cap":50,"daily_researched_target":10}),
                              ("core",{"qualified_threshold":65})):
                both("INSERT INTO discovery_settings(setting_key,value_json,updated_at) VALUES(?,?,?) ON CONFLICT(setting_key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                     (key,json.dumps(value),stamp_day))
            policy=DAS.get_policy(local)
            assert DAS.get_policy(admin,repository=repo)==policy;daily_checks+=1
            for rid,actor in (("DR-DA-FIXTURE","daily_acquisition"),("DR-MANUAL-FIXTURE","manual")):
                both("INSERT INTO discovery_runs(id,created_by,status,started_at) VALUES(?,?,?,?)",(rid,actor,"completed",stamp_day))
            for cid,rid,score,status in (
                ("PRO-DA-01","DR-DA-FIXTURE",80,"qualified"),
                ("PRO-DA-02","DR-DA-FIXTURE",60,"discovered"),
                ("PRO-DA-MANUAL","DR-MANUAL-FIXTURE",90,"qualified")):
                both("""INSERT INTO prospect_candidates(id,company_name,discovery_run_id,total_score,discovery_status,created_at,updated_at,last_contact_research_at,contact_research_status)
                         VALUES(?,?,?,?,?,?,?,?,?)""",(cid,cid,rid,score,status,stamp_day,stamp_day,stamp_day,"contact_found"))
            payload={"results":[
                {"item":{"source_ref":"PRO-DA-01"},"status":"researched","research":{"accepted_contact_ids":["SYN"]}},
                {"item":{"source_ref":"PRO-DA-01"},"status":"researched","research":{"state_after":"recommended"}},
                {"item":{"source_ref":"PRO-DA-02"},"status":"waiting"},
                {"item":{"source_ref":"PRO-DA-MANUAL"},"status":"error"}]}
            both("INSERT INTO agent_work_runs(id,actor,status,started_at,requested_limit,result_json) VALUES(?,?,?,?,?,?)",
                 ("AWR-DA-FIXTURE","daily_acquisition","completed",stamp_day,3,json.dumps(payload)))
            both("INSERT INTO agent_work_runs(id,actor,status,started_at,requested_limit,result_json) VALUES(?,?,?,?,?,?)",
                 ("AWR-DA-MANUAL","manual","completed",stamp_day,1,json.dumps({"results":[{"item":{"source_ref":"PRO-DA-MANUAL"},"status":"researched","research":{"accepted_contact_ids":["SYN"]}}]})))
            a=DAS._funnel_metrics(admin,day,policy,repository=repo)
            b=DAS._funnel_metrics(local,day,policy)
            assert a==b,(a,b);daily_checks+=1
            assert a["discovered"]==2;daily_checks+=1
            assert a["researched"]==1;daily_checks+=1
            assert a["qualified"]==1;daily_checks+=1
            a=DAS._system_activity_metrics(admin,day,policy,repository=repo)
            assert a==DAS._system_activity_metrics(local,day,policy);daily_checks+=1
            assert a["discovered"]==3 and a["researched"]==3 and a["qualified"]==2;daily_checks+=1
            assert DAS._funnel_metrics(admin,"2026-12-13",policy,repository=repo)==DAS._funnel_metrics(local,"2026-12-13",policy);daily_checks+=1
            assert DAS._system_activity_metrics(admin,"2026-12-13",policy,repository=repo)==DAS._system_activity_metrics(local,"2026-12-13",policy);daily_checks+=1
            # The original funnel errors on invalid JSON for an eligible run.
            # Preserve that behavior, unlike the separate budget ledger parser.
            import sqlite3
            import psycopg
            both("INSERT INTO agent_work_runs(id,actor,status,started_at,requested_limit,result_json) VALUES(?,?,?,?,?,?)",
                 ("AWR-DA-INVALID","daily_acquisition","completed",day+" 11:00:00",1,"{invalid"))
            try:
                DAS._funnel_metrics(local,day,policy)
            except sqlite3.OperationalError:daily_checks+=1
            else:raise AssertionError("SQLite malformed JSON did not fail")
            try:
                with admin.transaction():
                    DAS._funnel_metrics(admin,day,policy,repository=repo)
            except psycopg.errors.InvalidTextRepresentation:daily_checks+=1
            else:raise AssertionError("PG malformed JSON did not fail")
        local.commit()
        print(json.dumps({"daily_acquisition_database_checks":daily_checks}),flush=True)
        interrupted_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql")
            sqlite_repo=PromotionRepository(local,dialect="sqlite")
            start="2026-12-14 09:00:00"
            now="2026-12-14 10:00:00"
            task="discover_procurement_contacts_v1"
            interrupted_fixtures=(
                ("INTERRUPT-COMPLETE","completed","new_codex_execution","receipt-fixture",True,"completed_receipt_requires_review",None),
                ("INTERRUPT-UNCERTAIN","result_uncertain",None,None,True,"interrupted_provider_outcome_wait","2026-12-15 00:00:00"),
                ("INTERRUPT-QUOTA","quota_exhausted",None,None,False,"daily_budget_exhausted","2026-12-15 00:00:00"),
                ("INTERRUPT-UNPAID",None,None,None,True,"interrupted_requeued",now),
                ("INTERRUPT-CACHE","completed","cached",None,True,"interrupted_requeued",now),
            )
            for cid,status,source,receipt,eligible,reason,due in interrupted_fixtures:
                both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(cid,cid,MS.ALEX_ID))
                both("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,created_at,updated_at) VALUES(?,?,?,?,?,?)",(cid,PCR.VERSION,"running",8,start,start))
                if status:
                    both("""INSERT INTO provider_call_audit(id,customer_id,task_name,prompt_version,provider_mode,status,skill_routing_version,started_at,receipt_source,receipt_id)
                         VALUES(?,?,?,?,?,?,?,?,?,?)""",("PCA-"+cid,cid,task,"fixture","fixture",status,"fixture",start,source,receipt))
            ids={x[0] for x in interrupted_fixtures}
            pg_rows={r["customer_id"]:r for r in repo.rows("schedule_interrupted") if r["customer_id"] in ids}
            sq_rows={r["customer_id"]:r for r in sqlite_repo.rows("schedule_interrupted") if r["customer_id"] in ids}
            assert set(pg_rows)==set(sq_rows)==ids;interrupted_checks+=1
            before=admin.execute("SELECT count(*) FROM provider_call_audit").fetchone()[0]
            for cid,status,source,receipt,eligible,reason,due in interrupted_fixtures:
                calls=EFF.audit_rows(admin,since=start,task_name=task,repository=repo)
                assert calls==EFF.audit_rows(local,since=start,task_name=task);interrupted_checks+=1
                def budget():
                    if receipt:raise AssertionError("Completed receipt must not request budget")
                    return {"eligible":eligible}
                a=SCHED._interrupted_decision(pg_rows[cid],calls,now,budget=budget)
                b=SCHED._interrupted_decision(sq_rows[cid],calls,now,budget=budget)
                assert a==b==(reason,due,receipt);interrupted_checks+=1
                with patch("db.now_str",return_value=now):
                    assert SCHED._persist_interrupted(admin,pg_rows[cid],a,now,repository=repo)==SCHED._persist_interrupted(local,sq_rows[cid],b,now,repository=sqlite_repo);interrupted_checks+=1
                row=repo.row("procurement_row",cid)
                assert dict(row)==dict(sqlite_repo.row("procurement_row",cid));interrupted_checks+=1
                assert row["attempt_count"]==8 and row["next_due_at"]==due and row["status"]==("result_review" if receipt else "deferred");interrupted_checks+=1
                audit_sql="SELECT field,old_value,new_value,actor,reason,changed_at FROM change_log WHERE entity_id="
                assert tuple(admin.execute(audit_sql+"%s",(cid,)).fetchone())==tuple(local.execute(audit_sql+"?",(cid,)).fetchone());interrupted_checks+=1
            assert not any(r["customer_id"] in ids for r in repo.rows("schedule_interrupted"));interrupted_checks+=1
            assert admin.execute("SELECT count(*) FROM provider_call_audit").fetchone()[0]==before;interrupted_checks+=1
            assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id LIKE 'INTERRUPT-%'").fetchone()[0]==0;interrupted_checks+=1
        local.commit()
        print(json.dumps({"procurement_interrupted_database_checks":interrupted_checks}),flush=True)
        import lanjing_intake_dependency_recovery as DEP
        from postgres_runtime_pool import PROCUREMENT_WORKER_LOCK
        worker_chain_checks=0
        day="2026-12-16"
        start=day+" 09:00:00"
        now=day+" 10:00:00"
        tomorrow=SCHED.next_day(now)
        cid="CHAIN-READY"
        # Disposable admin fixture only, not an authenticated runtime entry.
        # Preserve the same session across transaction boundaries.
        assert admin.execute("SELECT pg_try_advisory_lock(%s)",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0]
        try:
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=ProviderAuditRepository(admin,dialect="postgresql")
                sqrepo=ProviderAuditRepository(local)
                for k,owner,reason,due,updated in (
                    (cid,MS.ALEX_ID,"manual_budget_reserved",tomorrow,start),
                    ("CHAIN-FULL","usr_budget_fixture","manual_budget_reserved",tomorrow,start),
                    ("CHAIN-OTHER",MS.ALEX_ID,"daily_budget_exhausted",tomorrow,start),
                    ("CHAIN-OLD",MS.ALEX_ID,"manual_budget_reserved",tomorrow,"2026-12-15 09:00:00"),
                    ("CHAIN-DUE",MS.ALEX_ID,"manual_budget_reserved",start,start),
                ):
                    both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(k,k,owner))
                    both("""INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?)""",(k,PCR.VERSION,"deferred",1,due,reason,updated,updated))
                both("""INSERT INTO provider_call_audit(id,customer_id,task_name,prompt_version,provider_mode,status,skill_routing_version,started_at,receipt_source)
                         VALUES(?,?,?,?,?,?,?,?,?)""",("PCA-CHAIN-FULL","CHAIN-FULL","discover_procurement_contacts_v1","fixture","fixture","completed","fixture",start,"new_http_execution"))
                def get_budget(dbconn,r,owner):
                    return PCR._provider_research_budget_from_config(dbconn,now,owner_user_id=owner,
                        usage_breakdown=False,repository=r,configuration=(True,True,1))
                for k,expected in ((MS.ALEX_ID,True),("usr_budget_fixture",False)):
                    a=get_budget(admin,repo,k)
                    assert a==get_budget(local,sqrepo,k) and a["eligible"]==expected;worker_chain_checks+=1
                with patch("db.now_str",return_value=now):
                    assert DEP._release_old_reservations(admin,now,repository=repo,budget_for_owner=lambda o:get_budget(admin,repo,o))==DEP._release_old_reservations(local,now,repository=sqrepo,budget_for_owner=lambda o:get_budget(local,sqrepo,o))==1;worker_chain_checks+=1
                for k,expected in ((cid,"manual_reservation_removed"),("CHAIN-FULL","manual_budget_reserved"),("CHAIN-OTHER","daily_budget_exhausted"),("CHAIN-OLD","manual_budget_reserved"),("CHAIN-DUE","manual_budget_reserved")):
                    a=repo.row("procurement_row",k)
                    assert dict(a)==dict(sqrepo.row("procurement_row",k)) and a["last_error"]==expected;worker_chain_checks+=1
                assert DEP._release_old_reservations(admin,now,repository=repo,budget_for_owner=lambda o:get_budget(admin,repo,o))==0;worker_chain_checks+=1
                assert admin.execute("SELECT count(*) FROM change_log WHERE entity_id=%s AND field='procurement_budget_wait'",(cid,)).fetchone()[0]==1;worker_chain_checks+=1
            local.commit()
            # Commit original start bookkeeping separately from result persistence.
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=PromotionRepository(admin,dialect="postgresql")
                customer=dict(repo.row("post_customer",cid))
                sqcustomer=dict(sqrepo.row("post_customer",cid))
                attempts=PCR._start_research_record(admin,customer,customer["name"],now,repository=repo)
                assert attempts==PCR._start_research_record(local,sqcustomer,sqcustomer["name"],now)==1;worker_chain_checks+=1
                assert repo.row("procurement_row",cid)["status"]=="running";worker_chain_checks+=1
            local.commit()
            # Simulate interruption after durable claim, before any paid call.
            reserve_id="CHAIN-STARTUP-RESERVE"
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(reserve_id,reserve_id,MS.ALEX_ID))
                both("""INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,last_error,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",(reserve_id,PCR.VERSION,"deferred",1,tomorrow,"manual_budget_reserved",start,start))
            local.commit()
            startup_checks=0
            def recover_startup(pgrepo):
                with patch("db.now_str",return_value=now):
                    a=PCR._recover_worker_startup(admin,now,repository=pgrepo,budget_for_owner=lambda o:get_budget(admin,pgrepo,o))
                    with patch.object(PCR,"_provider_research_budget",side_effect=lambda c,t,owner_user_id=None:get_budget(c,sqrepo,owner_user_id)):
                        b=PCR._recover_worker_startup(local,now)
                assert sorted(a[0],key=lambda x:x["customer_id"])==sorted(b[0],key=lambda x:x["customer_id"])
                assert a[1]==b[1]==1
                assert {"customer_id":cid,"reason":"interrupted_requeued","next_due_at":now} in a[0]
                assert pgrepo.row("procurement_row",cid)["status"]=="deferred"
                assert pgrepo.row("procurement_row",reserve_id)["last_error"]=="manual_reservation_removed"
                for target in (cid,reserve_id):
                    assert dict(pgrepo.row("procurement_row",target))==dict(sqrepo.row("procurement_row",target))
                return a
            # Both recovery and release must roll back together, including
            # their audit rows, when the caller cannot commit.
            local.execute("SAVEPOINT startup_fixture")
            with admin.transaction(force_rollback=True):
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=ProviderAuditRepository(admin,dialect="postgresql")
                recover_startup(repo);startup_checks+=4
            local.execute("ROLLBACK TO startup_fixture")
            local.execute("RELEASE startup_fixture")
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=ProviderAuditRepository(admin,dialect="postgresql")
                for target,status,reason in ((cid,"running",None),(reserve_id,"deferred","manual_budget_reserved")):
                    row=repo.row("procurement_row",target)
                    assert row["status"]==status and dict(row)==dict(sqrepo.row("procurement_row",target));startup_checks+=1
                    if reason is not None:assert row["last_error"]==reason
                assert admin.execute("SELECT count(*) FROM change_log WHERE entity_id=%s",(reserve_id,)).fetchone()[0]==0;startup_checks+=1
                assert local.execute("SELECT count(*) FROM change_log WHERE entity_id=?",(reserve_id,)).fetchone()[0]==0;startup_checks+=1
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=ProviderAuditRepository(admin,dialect="postgresql")
                pgrow=next(r for r in repo.rows("schedule_interrupted") if r["customer_id"]==cid)
                sqrow=next(r for r in sqrepo.rows("schedule_interrupted") if r["customer_id"]==cid)
                calls=EFF.audit_rows(admin,since=now,task_name="discover_procurement_contacts_v1",repository=repo)
                decision=SCHED._interrupted_decision(pgrow,calls,now,budget=lambda:get_budget(admin,repo,MS.ALEX_ID))
                assert decision==SCHED._interrupted_decision(sqrow,EFF.audit_rows(local,since=now,task_name="discover_procurement_contacts_v1"),now,budget=lambda:get_budget(local,sqrepo,MS.ALEX_ID))==("interrupted_requeued",now,None);worker_chain_checks+=1
                recover_startup(repo);startup_checks+=4
                worker_chain_checks+=1
                assert dict(repo.row("procurement_row",cid))==dict(sqrepo.row("procurement_row",cid));worker_chain_checks+=1
                assert repo.row("procurement_row",cid)["attempt_count"]==2;worker_chain_checks+=1
                assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE customer_id=%s",(cid,)).fetchone()[0]==0;worker_chain_checks+=1
                assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id=%s",(cid,)).fetchone()[0]==0;worker_chain_checks+=1
            local.commit()
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=ProviderAuditRepository(admin,dialect="postgresql")
                assert PCR._recover_worker_startup(admin,now,repository=repo,budget_for_owner=lambda o:get_budget(admin,repo,o))==([],0);startup_checks+=1
                with patch.object(PCR,"_provider_research_budget",side_effect=lambda c,t,owner_user_id=None:get_budget(c,sqrepo,owner_user_id)):
                    assert PCR._recover_worker_startup(local,now)==([],0);startup_checks+=1
                assert repo.row("procurement_row",reserve_id)["last_error"]=="manual_reservation_removed";startup_checks+=1
            local.commit()
            print(json.dumps({"procurement_startup_recovery_checks":startup_checks}),flush=True)
        finally:
            assert admin.execute("SELECT pg_advisory_unlock(%s)",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0]
        print(json.dumps({"procurement_worker_database_chain_checks":worker_chain_checks}),flush=True)
        # Exercise the same transaction-boundary helpers now used by
        # the original SQLite _run_one, using only a disposable PG session.
        from postgres_runtime_pool import _WorkerSession
        from dispatch_dependency_state import worker_write_transaction
        from functools import partial
        from contextlib import contextmanager
        boundary_checks=0
        cid="TX-BOUNDARY-SYN"
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            both("INSERT INTO customers(id,name,domain,owner_user_id) VALUES(?,?,?,?)",(cid,cid,"boundary.example.invalid",MS.ALEX_ID))
            customer=dict(PromotionRepository(admin,dialect="postgresql").row("post_customer",cid))
        local.commit()
        assert admin.execute("SELECT pg_try_advisory_lock(%s)",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0]
        session=_WorkerSession(admin)
        @contextmanager
        def pg_write():
            with session.transaction() as conn:
                conn.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                yield conn
        sq_write=partial(worker_write_transaction,local)
        try:
            stale_customer={**customer,"domain":"changed.example.invalid"}
            assert PCR._claim_research_transaction(pg_write,stale_customer,cid,now,dialect="postgresql") is None;boundary_checks+=1
            assert PCR._claim_research_transaction(sq_write,stale_customer,cid,now) is None;boundary_checks+=1
            assert not local.in_transaction;boundary_checks+=1
            assert admin.execute("SELECT count(*) FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(cid,)).fetchone()[0]==0;boundary_checks+=1
            a=PCR._claim_research_transaction(pg_write,customer,cid,now,dialect="postgresql")
            b=PCR._claim_research_transaction(sq_write,customer,cid,now)
            assert a==b==0;boundary_checks+=1
            assert not local.in_transaction;boundary_checks+=1
            with closing(PG.connect(root)) as observer:
                row=observer.execute("SELECT status,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(cid,)).fetchone()
                assert tuple(row)==("running",1);boundary_checks+=1
            result={"findings":[],"coverage":[],"ai_fallback_status":"completed"}
            args=(customer,cid,result,a,now,False,{"reason":"daily_budget_exhausted"},{})
            with patch.object(PCR,"now_str",return_value=now):
                x=PCR._save_research_transaction(pg_write,*args,dialect="postgresql",
                    repository_factory=lambda c:PromotionRepository(c,dialect="postgresql",id_allocator=lambda t:c.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0]))
                y=PCR._save_research_transaction(sq_write,*args)
            assert x==y and x["action"]=="retry";boundary_checks+=1
            assert not local.in_transaction;boundary_checks+=1
            with closing(PG.connect(root)) as observer:
                row=observer.execute("SELECT * FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(cid,)).fetchone()
                assert dict(row)==dict(local.execute("SELECT * FROM crm_procurement_research WHERE customer_id=?",(cid,)).fetchone());boundary_checks+=1
                assert observer.execute("SELECT count(*) FROM p3_prospect.provider_call_audit WHERE customer_id=%s",(cid,)).fetchone()[0]==0;boundary_checks+=1
                assert observer.execute("SELECT count(*) FROM p3_prospect.email_outbox WHERE customer_id=%s",(cid,)).fetchone()[0]==0;boundary_checks+=1
            # Latest mainline uncertain-result protection must survive the
            # shared persistence transaction, not become a normal retry.
            later=SCHED.next_day(now)
            assert PCR._claim_research_transaction(pg_write,customer,cid,later,dialect="postgresql")==PCR._claim_research_transaction(sq_write,customer,cid,later)==1;boundary_checks+=1
            result={"findings":[],"coverage":[],"ai_fallback_status":"result_uncertain"}
            args=(customer,cid,result,1,later,False,{"reason":"daily_budget_exhausted"},{})
            with patch.object(PCR,"now_str",return_value=later):
                x=PCR._save_research_transaction(pg_write,*args,dialect="postgresql",
                    repository_factory=lambda c:PromotionRepository(c,dialect="postgresql",id_allocator=lambda t:c.execute("UPDATE business_id_counters SET n=n+1 WHERE entity=%s RETURNING n",(t,)).fetchone()[0]))
                y=PCR._save_research_transaction(sq_write,*args)
            assert x==y and x["action"]=="result_review";boundary_checks+=1
            with closing(PG.connect(root)) as observer:
                row=observer.execute("SELECT status,last_error,next_due_at,attempt_count FROM p3_prospect.crm_procurement_research WHERE customer_id=%s",(cid,)).fetchone()
                assert tuple(row)==tuple(local.execute("SELECT status,last_error,next_due_at,attempt_count FROM crm_procurement_research WHERE customer_id=?",(cid,)).fetchone())==("result_review","provider_result_uncertain",None,2);boundary_checks+=1
        finally:
            session._active=False
            assert admin.execute("SELECT pg_advisory_unlock(%s)",(PROCUREMENT_WORKER_LOCK,)).fetchone()[0]
        print(json.dumps({"original_procurement_transaction_boundary_checks":boundary_checks}),flush=True)
        precheck_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql")
            sqrepo=PromotionRepository(local,dialect="sqlite")
            stamp="2026-12-17 09:00:00"
            next_due="2026-12-18 09:00:00"
            for cid in ("PRECHECK-NEW","PRECHECK-OLD","PRECHECK-PENDING","PRECHECK-RETRY","PRECHECK-CONTACT","PRECHECK-OUTBOX","PRECHECK-CLOSED"):
                both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(cid,cid,MS.ALEX_ID))
            both("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,created_at,updated_at) VALUES(?,?,?,?,?,?)",("PRECHECK-OLD",PCR.VERSION,"retry",4,stamp,stamp))
            # Verify the original fixed persistence queries only, not a
            # replacement for identity, procurement or business evidence checks.
            for cid,attempts in (("PRECHECK-NEW",0),("PRECHECK-OLD",4)):
                for r in (repo,sqrepo):
                    old=r.row("research_attempt_count",cid)
                    count=int(old["attempt_count"]) if old else 0
                    assert count==attempts
                    r._lookup("research_identity_hold",cid,PCR.VERSION,count,next_due,"identity_presearch:unresolved",stamp,stamp)
                a=repo.row("procurement_row",cid)
                assert dict(a)==dict(sqrepo.row("procurement_row",cid));precheck_checks+=1
                assert (a["status"],a["attempt_count"],a["next_due_at"])==("identity_hold",attempts,next_due);precheck_checks+=1
                for r in (repo,sqrepo):
                    assert r.row("research_recovery_active",cid) is None
                    r._lookup("research_reuse_buyer",cid,PCR.VERSION,"2027-01-16 09:00:00",stamp,stamp)
                a=repo.row("procurement_row",cid)
                assert dict(a)==dict(sqrepo.row("procurement_row",cid));precheck_checks+=1
                assert a["status"]=="done" and a["attempt_count"]==attempts;precheck_checks+=1
            both("""INSERT INTO crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",("PRECHECK-OLD",MS.ALEX_ID,"FIXTURE-FAILED","failed@fixture.example",stamp,"invalid","researching",stamp,stamp))
            assert tuple(repo.row("research_recovery_active","PRECHECK-OLD"))==tuple(sqrepo.row("research_recovery_active","PRECHECK-OLD"))==(1,);precheck_checks+=1
            for cid,stage,outbox,expected in (
                ("PRECHECK-PENDING","pending",None,"category_evidence_waiting"),
                ("PRECHECK-RETRY","retry",None,"category_evidence_waiting"),
                ("PRECHECK-CONTACT","contact_research_pending",None,"category_evidence_waiting"),
                ("PRECHECK-OUTBOX","pending","FIXTURE-OUTBOX","pending"),
                ("PRECHECK-CLOSED","done",None,"done"),
            ):
                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,outbox_id,updated_at) VALUES(?,?,?,?,?)",(cid,stage,stamp,outbox,stamp))
                assert repo._lookup("research_intake_wait",next_due,cid).rowcount==sqrepo._lookup("research_intake_wait",next_due,cid).rowcount==int(stage!=expected);precheck_checks+=1
                a=admin.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=%s",(cid,)).fetchone()
                b=local.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,)).fetchone()
                assert dict(a)==dict(b) and a["stage"]==expected;precheck_checks+=1
            assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE customer_id LIKE 'PRECHECK-%'").fetchone()[0]==0;precheck_checks+=1
            assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id LIKE 'PRECHECK-%'").fetchone()[0]==0;precheck_checks+=1
        local.commit()
        print(json.dumps({"procurement_precheck_sql_checks":precheck_checks}),flush=True)
        import lanjing_intake_progress_service as PROGRESS
        import lanjing_intake_dependency_recovery as DEPENDENCY
        intake_progress_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=PromotionRepository(admin,dialect="postgresql")
            cid="INTAKE-PROGRESS-SYN"
            both("INSERT INTO customers(id,name,domain,country,status,owner_user_id,source_primary) VALUES(?,?,?,?,?,?,?)",
                (cid,"Fixture Compounder","progress.example.invalid","India","待背调",MS.ALEX_ID,"Customer Intake"))
            def compare_progress(expected):
                a=PROGRESS.project(admin,cid,repository=repo)
                b=PROGRESS.project(local,cid)
                assert a==b,(a,b)
                x=DEPENDENCY.business_evidence(admin,cid,repository=repo)
                assert x==DEPENDENCY.business_evidence(local,cid) and x["ready"]==expected,x
                return 2
            intake_progress_checks+=compare_progress(False)
            both("INSERT INTO crm_customer_intake(id,owner_user_id,source,request_key,status,customer_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                ("INT-PROGRESS-SYN",MS.ALEX_ID,"manual_quick","progress-fixture","created_hold",cid,stamp,stamp))
            intake_progress_checks+=compare_progress(False)
            both("INSERT INTO crm_intake_research_jobs(id,intake_id,customer_id,status,due_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                ("IRJ-PROGRESS-SYN","INT-PROGRESS-SYN",cid,"retry",stamp,stamp,stamp))
            intake_progress_checks+=compare_progress(False)
            def evidence(site,category):
                return json.dumps({"official_evidence":1,"official_findings":[{"site":site,"company_type":category,"application_keywords":[],"product_matches":[]}]})
            for site,category,ready in (("other.example.invalid","compounder",False),
                    ("progress.example.invalid","unknown",False),("progress.example.invalid","compounder",True)):
                both("UPDATE crm_intake_research_jobs SET status='done',result_json=? WHERE customer_id=?",(evidence(site,category),cid))
                intake_progress_checks+=compare_progress(ready)
            both("UPDATE customers SET country=NULL WHERE id=?",(cid,))
            intake_progress_checks+=compare_progress(False)
            both("UPDATE customers SET country='India' WHERE id=?",(cid,))
            both("INSERT INTO contacts(id,customer_id,name,role,email,wechat,verify_result) VALUES(?,?,?,?,?,?,?)",
                ("CON-PROGRESS-SYN",cid,"Fixture Contact","Buyer","buyer@progress.example.invalid","fixture-wechat","待核验"))
            intake_progress_checks+=compare_progress(True)
            assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id=%s",(cid,)).fetchone()[0]==0;intake_progress_checks+=1
            assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE customer_id=%s",(cid,)).fetchone()[0]==0;intake_progress_checks+=1
        local.commit()
        print(json.dumps({"intake_progress_database_checks":intake_progress_checks}),flush=True)
        admission_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=ProviderAuditRepository(admin,dialect="postgresql")
            sqrepo=ProviderAuditRepository(local,dialect="sqlite")
            def compare_admission(cid,cap):
                def budget(c,r,owner):
                    return PCR._provider_research_budget_from_config(c,stamp,owner_user_id=owner,
                        usage_breakdown=False,repository=r,configuration=(True,True,cap))
                customer=dict(repo.row("post_customer",cid))
                with patch.object(PROCUREMENT,"enabled",return_value=True),patch.object(DEPENDENCY,"enabled",return_value=True):
                    a=PCR._admission_and_context(admin,customer,stamp,repository=repo,
                        budget_for_owner=lambda o:budget(admin,repo,o))
                    with patch.object(PCR,"_provider_research_budget",side_effect=lambda c,t,owner_user_id=None:budget(c,sqrepo,owner_user_id)):
                        b=PCR._admission_and_context(local,dict(sqrepo.row("post_customer",cid)),stamp)
                assert a==b,(a,b)
                return a
            cid="ADMISSION-SYN"
            both("INSERT INTO customers(id,name,domain,country,owner_user_id) VALUES(?,?,?,?,?)",
                (cid,"Fixture Compounder","admission.example.invalid","India",MS.ALEX_ID))
            a=compare_admission(cid,100)
            assert a[0] is None and not a[1] and a[2]["public_company"]["name"]=="Fixture Compounder";admission_checks+=1
            assert repo.row("procurement_row",cid) is None;admission_checks+=1
            a=compare_admission(cid,0)
            assert a[0]["action"]=="deferred" and a[0]["provider_budget"]["reason"]=="daily_budget_exhausted" and a[2] is None;admission_checks+=1
            assert dict(repo.row("procurement_row",cid))==dict(sqrepo.row("procurement_row",cid));admission_checks+=1
            assert repo.row("procurement_row",cid)["attempt_count"]==0;admission_checks+=1
            cid="ADMISSION-INTAKE"
            both("INSERT INTO customers(id,name,domain,owner_user_id,excluded,source_primary) VALUES(?,?,?,?,?,?)",
                (cid,"Fixture Intake","intake-admission.example.invalid",MS.ALEX_ID,1,"Customer Intake"))
            both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,updated_at) VALUES(?,?,?,?)",(cid,"pending",stamp,stamp))
            a=compare_admission(cid,0)
            assert a[0]["action"]=="business_evidence_wait" and a[0]["reason"]=="intake_link_unverified" and a[2] is None;admission_checks+=1
            assert dict(repo.row("procurement_row",cid))==dict(sqrepo.row("procurement_row",cid));admission_checks+=1
            assert admin.execute("SELECT stage FROM crm_intake_trial_jobs WHERE customer_id=%s",(cid,)).fetchone()[0]=="category_evidence_waiting";admission_checks+=1
            customer=dict(repo.row("post_customer",cid))
            try:PCR._admission_and_context(admin,customer,stamp,repository=repo)
            except ValueError:admission_checks+=1
            else:raise AssertionError("Missing PG budget contract accepted")
            try:PCR._admission_and_context(admin,customer,stamp,repository=sqrepo)
            except ValueError:admission_checks+=1
            else:raise AssertionError("Cross-connection admission repository accepted")
            assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE customer_id LIKE 'ADMISSION-%'").fetchone()[0]==0;admission_checks+=1
            assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id LIKE 'ADMISSION-%'").fetchone()[0]==0;admission_checks+=1
        local.commit()
        print(json.dumps({"procurement_admission_context_checks":admission_checks}),flush=True)
        # Read-only original Intake receipt projection, with an isolated
        # explicit directory. Never recover or archive a provider receipt.
        import email_ai_provider as AIP
        import tempfile
        import stat
        receipt_projection_checks=0
        with tempfile.TemporaryDirectory(prefix="intake-receipt-fixture-") as folder:
            base=Path(folder)
            root_receipts=base/"provider_receipts"
            root_receipts.mkdir(mode=0o700)
            with patch.object(AIP,"RUNTIME_SETTINGS_PATH",base/"settings.json"),admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=PromotionRepository(admin,dialect="postgresql")
                cid="INTAKE-PROGRESS-SYN"
                trial={"stage":"needs_human","last_error":"provider_receipt_unsettled:fixture"}
                both("INSERT INTO crm_intake_trial_jobs(customer_id,stage,next_attempt_at,last_error,updated_at) VALUES(?,?,?,?,?)",
                    (cid,trial["stage"],stamp,trial["last_error"],stamp))
                try:PROGRESS.project(admin,cid,repository=repo)
                except RuntimeError:receipt_projection_checks+=1
                else:raise AssertionError("Missing PG receipt root accepted")
                for bad_root in (Path("relative"),base/"missing"):
                    try:PROGRESS.provider_receipt_recovery(admin,cid,trial,repository=repo,receipt_root=bad_root)
                    except RuntimeError:receipt_projection_checks+=1
                    else:raise AssertionError("Invalid PG receipt root accepted")
                public=base/"public"
                public.mkdir()
                public.chmod(0o755)
                link=base/"linked-receipts"
                link.symlink_to(root_receipts,target_is_directory=True)
                for bad_root in (public,link):
                    try:PROGRESS.provider_receipt_recovery(admin,cid,trial,repository=repo,receipt_root=bad_root)
                    except RuntimeError:receipt_projection_checks+=1
                    else:raise AssertionError("Non-private PG receipt root accepted")
                assert stat.S_IMODE(public.stat().st_mode)==0o755;receipt_projection_checks+=1
                def compare_receipt():
                    a=PROGRESS.project(admin,cid,repository=repo,receipt_root=root_receipts)
                    b=PROGRESS.project(local,cid)
                    assert a==b,(a,b)
                    return a["provider_receipt_recovery"]
                assert compare_receipt()=={"available":False};receipt_projection_checks+=1
                prefix="a"*20
                both("""INSERT INTO provider_call_audit(id,task_name,prompt_version,provider_mode,status,customer_id,
                    skill_routing_version,started_at,receipt_source,receipt_id) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    ("PCA-RECEIPT-PROJECTION","generate_initial_outreach_v1","fixture","fixture","failed",cid,"fixture",stamp,"deduplicated_no_call",prefix))
                assert compare_receipt()["status"]=="missing_or_ambiguous";receipt_projection_checks+=1
                path=root_receipts/(prefix+"b"*44)
                path.mkdir(mode=0o700)
                raw=json.dumps({"status":"completed","created_at":"2026-01-01T00:00:00+00:00"})
                (path/"state.json").write_text(raw,encoding="utf-8")
                result=compare_receipt()
                assert result["available"] and result["status"]=="completed" and not result["can_confirm"];receipt_projection_checks+=1
                assert (path/"state.json").read_text(encoding="utf-8")==raw;receipt_projection_checks+=1
                assert not (root_receipts/".retry_archive").exists();receipt_projection_checks+=1
                assert DEPENDENCY.business_evidence(admin,cid,repository=repo,receipt_root=root_receipts)==DEPENDENCY.business_evidence(local,cid);receipt_projection_checks+=1
        local.commit()
        print(json.dumps({"intake_receipt_projection_checks":receipt_projection_checks}),flush=True)
        queue_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            stamp="2026-12-18 09:00:00"
            future="2026-12-19 09:00:00"
            queue_fixtures=(
                ("QCHAIN-NEW","fixture.example",0,None,0,None,"research_required",None,"researching","queued_existing_bounded_procurement_worker"),
                ("QCHAIN-RUN","fixture.example",0,"running",2,None,"research_required",None,"researching","existing_research_currently_running"),
                ("QCHAIN-COOL","fixture.example",0,"done_no_buyer",2,future,"researching",1,"researching","waiting_original_research_cooldown"),
                ("QCHAIN-LIMIT","fixture.example",0,"done_no_buyer",4,future,"researching",1,"needs_human","bounded_procurement_research_exhausted"),
                ("QCHAIN-DOMAIN",None,0,None,0,None,"research_required",None,"needs_human","company_official_domain_not_yet_verified"),
                ("QCHAIN-INACTIVE","fixture.example",1,None,0,None,"research_required",None,"needs_human","customer_inactive_or_merged"),
                ("QCHAIN-OLD","fixture.example",0,"retry",2,future,"research_required",None,"researching","queued_existing_bounded_procurement_worker"),
            )
            with patch.object(REC,"nowstr",return_value=stamp),patch.object(REC,"later",return_value="2026-12-18 09:20:00"),patch.object(NOTICE,"now_str",return_value=stamp):
                for cid,domain,excluded,status,attempts,due,state,baseline,expected,reason in queue_fixtures:
                    both("INSERT INTO customers(id,name,owner_user_id,domain,excluded) VALUES(?,?,?,?,?)",(cid,cid,MS.ALEX_ID,domain,excluded))
                    if status:
                        both("INSERT INTO crm_procurement_research(customer_id,version,status,attempt_count,next_due_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",(cid,PCR.VERSION,status,attempts,due,stamp,stamp))
                    both("""INSERT INTO crm_contact_recovery_jobs(customer_id,owner_user_id,failed_contact_id,failed_email,verification_at,verification_reason,state,research_attempts_at_start,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",(cid,MS.ALEX_ID,"FIXTURE-CON",cid.lower()+"@fixture.example",stamp,"invalid",state,baseline,stamp,stamp))
                    def read_job(dbconn,marker):
                        return dict(dbconn.execute("SELECT * FROM crm_contact_recovery_jobs WHERE customer_id="+marker,(cid,)).fetchone())
                    a=REC._queue_research_record(admin,read_job(admin,"%s"),repository=repo)
                    b=REC._queue_research_record(local,read_job(local,"?"),repository=sqrepo)
                    assert {k:v for k,v in a.items() if k!="id"}=={k:v for k,v in b.items() if k!="id"};queue_checks+=1
                    assert a["state"]==expected and a["last_reason"]==reason;queue_checks+=1
                    assert REC._research_state(admin,cid,repository=repo)==REC._research_state(local,cid);queue_checks+=1
                    assert a["research_attempts_at_start"]==(attempts if baseline is None else baseline);queue_checks+=1
                    if cid=="QCHAIN-COOL":
                        assert a["next_worker_at"]==future;queue_checks+=1
                    assert REC._existing_outbox_protection(admin,a,repository=repo)==REC._existing_outbox_protection(local,b)==None;queue_checks+=1
                assert admin.execute("SELECT count(*) FROM email_outbox WHERE customer_id LIKE 'QCHAIN-%'").fetchone()[0]==0;queue_checks+=1
                assert admin.execute("SELECT count(*) FROM provider_call_audit WHERE customer_id LIKE 'QCHAIN-%'").fetchone()[0]==0;queue_checks+=1
        local.commit()
        print(json.dumps({"qev_recovery_queue_database_checks":queue_checks}),flush=True)
        protection_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            stamp="2026-12-20 09:00:00"
            def normalize_jobs(rows):
                return [{k:v for k,v in dict(r).items() if k!="id"} for r in rows]
            for ids in (None,[],["QCHAIN-NEW"],["QCHAIN-LIMIT","QCHAIN-COOL"],["QCHAIN-RUN","QCHAIN-OLD"]):
                for limit in (1,100):
                    assert normalize_jobs(repo.recovery_due(stamp,limit,ids))==normalize_jobs(sqrepo.recovery_due(stamp,limit,ids))
                    protection_checks+=1
            for cid,status,reply,expected in (
                ("QMAIL-DRAFT","draft",False,"existing_unapproved_or_queued_email_requires_safe_replacement"),
                ("QMAIL-APPROVED","approved",False,"existing_unapproved_or_queued_email_requires_safe_replacement"),
                ("QMAIL-SCHEDULED","scheduled",False,"existing_unapproved_or_queued_email_requires_safe_replacement"),
                ("QMAIL-SENT","sent",False,None),
                ("QMAIL-REPLY","sent",True,"existing_customer_reply_requires_thread_review"),
                ("QMAIL-ARCHIVE","sent_archive_failed",True,"existing_customer_reply_requires_thread_review"),
                ("QMAIL-CANCELLED","cancelled",False,None),
                ("QMAIL-FAILED","failed",False,None),
            ):
                both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(cid,cid,MS.ALEX_ID))
                both("INSERT INTO email_outbox(id,customer_id,to_addr,status,created_at) VALUES(?,?,?,?,?)",("EML-"+cid,cid,"fixture@example.invalid",status,stamp))
                if reply:
                    both("INSERT INTO events(id,customer_id,channel,direction,event_type) VALUES(?,?,?,?,?)",("EVT-"+cid,cid,"email","in","客户回复"))
                a=REC._existing_outbox_protection(admin,{"customer_id":cid},repository=repo)
                assert a==REC._existing_outbox_protection(local,{"customer_id":cid})==expected;protection_checks+=1
                assert [dict(r) for r in repo.query("recovery_recent_mails",cid)]==[dict(r) for r in sqrepo.query("recovery_recent_mails",cid)];protection_checks+=1
            # Original inbound-table branch, independent from events.
            for label,kind,match,expected in (
                ("APPLIED","reply","applied","existing_customer_reply_requires_thread_review"),
                ("AUTO","auto_reply","applied",None),
                ("UNMATCHED","reply","unmatched",None),
                ("AMBIGUOUS","reply","ambiguous",None),
            ):
                cid="QMAIL-IN-"+label
                eid="EML-"+cid
                both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",(cid,cid,MS.ALEX_ID))
                both("INSERT INTO email_outbox(id,customer_id,to_addr,status,created_at) VALUES(?,?,?,?,?)",(eid,cid,"fixture@example.invalid","sent",stamp))
                both("""INSERT INTO email_inbound(id,imap_folder,imap_uid,kind,match_status,customer_id,outbox_id,received_at_bj)
                      VALUES(?,?,?,?,?,?,?,?)""",("IN-"+cid,"fixture",label,kind,match,cid,eid,stamp))
                assert REC._existing_outbox_protection(admin,{"customer_id":cid},repository=repo)==REC._existing_outbox_protection(local,{"customer_id":cid})==expected;protection_checks+=1
                assert [dict(r) for r in repo.query("recovery_recent_mails",cid)]==[dict(r) for r in sqrepo.query("recovery_recent_mails",cid)];protection_checks+=1
            for r in (repo,sqrepo):
                job=r.recovery_due(stamp,1,["QCHAIN-NEW"])[0]
                assert r.query("recovery_current",job["id"]).fetchone()["customer_id"]=="QCHAIN-NEW";protection_checks+=1
                assert r.query("recovery_customer","QCHAIN-NEW").fetchone()["owner_user_id"]==MS.ALEX_ID;protection_checks+=1
                r.query("recovery_checked",'[{"contact_id":"fixture"}]',job["id"])
                assert r.query("recovery_current",job["id"]).fetchone()["candidates_checked"]=='[{"contact_id":"fixture"}]';protection_checks+=1
                r.query("recovery_retry_wait","worker_fixture",stamp,stamp,job["id"])
                assert r.query("recovery_current",job["id"]).fetchone()["state"]=="retry_wait";protection_checks+=1
            assert dict(repo.query("recovery_original","RESULT-1@worker.example".lower()).fetchone())==dict(sqrepo.query("recovery_original","result-1@worker.example").fetchone());protection_checks+=1
            assert normalize_jobs(repo.recovery_due(stamp,100,["QCHAIN-NEW"]))==normalize_jobs(sqrepo.recovery_due(stamp,100,["QCHAIN-NEW"]));protection_checks+=1
        local.commit()
        print(json.dumps({"qev_recovery_entry_sql_checks":protection_checks}),flush=True)
        import qev_durable_intents as INTENTS
        from customer_intake import HOLD
        intent_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            stamp="2026-12-22 09:00:00"
            proof={"evidence":"fixture","evidence_id":"fixture-proof","checked_at":stamp}
            for label,status,verdict,paid in (
                ("new",None,None,False),("queued","queued",None,False),
                ("paid","retry",None,True),("verifying","verifying",None,False),
                ("invalid","blocked","invalid",True),("valid","passed","valid",True),
            ):
                addr="intent-"+label+"@example.invalid"
                if status:
                    both("INSERT INTO crm_qev_verifications(email,status,verdict,updated_at) VALUES(?,?,?,?)",(addr,status,verdict,stamp))
                if paid:
                    both("INSERT INTO crm_qev_api_audit(email,requested_at,result,charged_candidate) VALUES(?,?,?,?)",(addr,stamp,"fixture",1))
                with patch.object(QEV,"_now",return_value=datetime.fromisoformat(stamp)):
                    QEV._mark_historical(admin,addr,proof,repository=repo)
                    QEV._mark_historical(local,addr,proof)
                    a=repo.query("verification",addr).fetchone()
                    assert dict(a)==dict(sqrepo.query("verification",addr).fetchone());intent_checks+=1
                    assert a["status"]==("historical_reachable" if label in ("new","queued") else status) and a["verdict"]==verdict;intent_checks+=1
                    QEV._mark_historical(admin,addr,proof,repository=repo)
                    assert dict(a)==dict(repo.query("verification",addr).fetchone());intent_checks+=1
            for r in (repo,sqrepo):
                r.query("gate_queue_new","intent-gate@example.invalid",stamp,stamp)
                r.query("gate_queue_existing","2026-12-23 09:00:00",stamp,"intent-gate@example.invalid")
            assert dict(repo.query("verification","intent-gate@example.invalid").fetchone())==dict(sqrepo.query("verification","intent-gate@example.invalid").fetchone());intent_checks+=1
            assert repo.query("intent_contacts_table").fetchone() and sqrepo.query("intent_contacts_table").fetchone();intent_checks+=1
            for label,excluded,dnc,verify,stage,expected in (
                ("ordinary",0,0,"通过",None,True),
                ("dnc",0,1,"通过",None,False),
                ("invalid",0,0,"退信",None,False),
                ("excluded",1,0,"通过",None,False),
                ("intake",1,0,"通过","qev_wait",True),
                ("intake-done",1,0,"通过","done",False),
            ):
                cid="INTENT-"+label
                addr=label+"@intent.example"
                both("INSERT INTO customers(id,name,owner_user_id,excluded,source_primary,status,exclude_reason) VALUES(?,?,?,?,?,?,?)",(cid,cid,MS.ALEX_ID,excluded,"Customer Intake" if stage else "fixture","待背调",HOLD if stage else None))
                both("INSERT INTO contacts(id,customer_id,email,is_do_not_send,verify_result) VALUES(?,?,?,?,?)",("CON-"+cid,cid,addr,dnc,verify))
                if stage:
                    both("INSERT INTO crm_intake_trial_jobs(customer_id,contact_id,stage,next_attempt_at,updated_at) VALUES(?,?,?,?,?)",(cid,"CON-"+cid,stage,stamp,stamp))
                d={"email":addr,"customer_id":cid,"contact_id":"CON-"+cid}
                assert INTENTS._current_intent_address(admin,d,repository=repo)==INTENTS._current_intent_address(local,d,repository=sqrepo)==(addr if expected else None);intent_checks+=1
                assert INTENTS._current_intent_address(admin,{**d,"email":"changed@intent.example"},repository=repo) is None;intent_checks+=1
            assert INTENTS._current_intent_address(admin,{"email":"ordinary@intent.example","customer_id":"INTENT-absent","contact_id":"CON-INTENT-ordinary"},repository=repo) is None;intent_checks+=1
        local.commit()
        print(json.dumps({"qev_gate_intent_sql_checks":intent_checks}),flush=True)
        from postgres_runtime_pool import OutcomeUnknown
        import stat
        file_checks=0
        intent_root=Path(root)/"qev-intent-fixture"
        addr="ordinary@intent.example"
        cid="INTENT-ordinary"
        contact="CON-"+cid
        stamp="2026-12-22 10:00:00"
        with admin.transaction(force_rollback=True):
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            for bad in (None,"relative-intents"):
                try:INTENTS.directory(admin,repository=repo,configured_path=bad)
                except ValueError:file_checks+=1
                else:raise AssertionError("Unconfigured PG intent path accepted")
            public_intents=Path(root)/"public-intents"
            public_intents.mkdir()
            public_intents.chmod(0o755)
            linked_intents=Path(root)/"linked-intents"
            linked_intents.symlink_to(public_intents,target_is_directory=True)
            for bad in (public_intents,linked_intents,public_intents/"missing-leaf"):
                try:INTENTS.directory(admin,repository=repo,configured_path=bad)
                except ValueError:file_checks+=1
                else:raise AssertionError("Unsafe PG intent path accepted")
            assert stat.S_IMODE(public_intents.stat().st_mode)==0o755;file_checks+=1
            INTENTS.remember(admin,addr,cid,contact,repository=repo,configured_path=intent_root)
            INTENTS.remember(admin,addr,cid,contact,repository=repo,configured_path=intent_root)
            paths=list(intent_root.glob("*.json"))
            assert len(paths)==1;file_checks+=1
            path=paths[0]
            assert stat.S_IMODE(path.stat().st_mode)==0o600;file_checks+=1
            assert stat.S_IMODE(intent_root.stat().st_mode)&0o077==0;file_checks+=1
            assert json.loads(path.read_text())=={"email":addr,"customer_id":cid,"contact_id":contact};file_checks+=1
            repo.query("gate_queue_new",addr,stamp,stamp)
        assert path.is_file();file_checks+=1
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            assert repo.query("verification",addr).fetchone() is None;file_checks+=1
        def failed_commit():
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                QEVRepository(admin,dialect="postgresql").query("gate_queue_new",addr,stamp,stamp)
                raise RuntimeError("fixture rollback")
        try:INTENTS._commit_and_remove(failed_commit,[path])
        except RuntimeError:assert path.is_file();file_checks+=1
        else:raise AssertionError("Rollback consumed intent")
        def commit_queue():
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                assert path.is_file()
                QEVRepository(admin,dialect="postgresql").query("gate_queue_new",addr,stamp,stamp)
        def unknown_commit():
            commit_queue()
            raise OutcomeUnknown("fixture lost acknowledgement after successful commit")
        try:INTENTS._commit_and_remove(unknown_commit,[path])
        except OutcomeUnknown:assert path.is_file();file_checks+=1
        else:raise AssertionError("Unknown outcome consumed intent")
        # Confirm the durable row on a later transaction, without repeating
        # the insert or invoking gate/Provider. Only then consume the fixture.
        def reconcile_committed():
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                row=QEVRepository(admin,dialect="postgresql").query("verification",addr).fetchone()
                assert row["status"]=="queued"
                assert path.is_file()
        assert INTENTS._commit_and_remove(reconcile_committed,[path])==1;file_checks+=1
        assert not path.exists();file_checks+=1
        print(json.dumps({"qev_intent_file_transaction_checks":file_checks}),flush=True)
        # Exercise the actual drain batch parser and current identity checks.
        # A valid PG intent is retained until the full gate role is integrated.
        batch_checks=0
        with tempfile.TemporaryDirectory(prefix="qev-batch-") as folder:
            batch_root=Path(folder)
            stale_file=batch_root/"01.json"
            stale_file.write_text(json.dumps({"email":"changed@intent.example","customer_id":"INTENT-ordinary","contact_id":"CON-INTENT-ordinary"}))
            bad_file=batch_root/"02.json"
            bad_file.write_text("{")
            symlink=batch_root/"03.json"
            symlink.symlink_to(stale_file)
            valid_file=batch_root/"04.json"
            valid_file.write_text(json.dumps({"email":"ordinary@intent.example","customer_id":"INTENT-ordinary","contact_id":"CON-INTENT-ordinary"}))
            with admin.transaction():
                admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                repo=QEVRepository(admin,dialect="postgresql")
                try:INTENTS._process_batch(admin,batch_root,200,repository=repo)
                except NotImplementedError:batch_checks+=1
                else:raise AssertionError("Unsupported valid PG intent was consumed")
                assert all(p.exists() for p in (stale_file,bad_file,symlink,valid_file));batch_checks+=1
                a=INTENTS._process_batch(admin,batch_root,3,repository=repo)
                b=INTENTS._process_batch(local,batch_root,3,repository=QEVRepository(local))
                assert a==b==[stale_file];batch_checks+=1
                assert stale_file.exists();batch_checks+=1
            assert INTENTS._commit_and_remove(lambda:None,a)==1;batch_checks+=1
            assert not stale_file.exists() and bad_file.exists() and symlink.is_symlink() and valid_file.exists();batch_checks+=1
        print(json.dumps({"qev_intent_batch_checks":batch_checks}),flush=True)
        # Only isolated database claims; no QEV transport, gate bypass,
        # or new role. The same transaction lock must serialize both the
        # DNS claim and the subsequent daily ledger reservation.
        from qev_repository import QEV_ADMISSION_LOCK
        admission_checks=0
        stamp="2026-12-24 10:00:00"
        stale="2026-12-24 09:45:00"
        day=stamp[:10]+" 00:00:00"
        addresses=("admission-a@example.invalid","admission-b@example.invalid")
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            for addr in addresses:
                admin.execute("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(%s,'queued',%s)",(addr,stale))
            # Existing synthetic audit rows consume all but one slot.
            used=QEVRepository(admin,dialect="postgresql").query("daily_used",day).fetchone()[0]
            assert used==0
            admin.execute("""INSERT INTO crm_qev_api_audit(email,requested_at,result)
                SELECT 'fixture-existing@example.invalid',%s,'passed' FROM generate_series(1,%s)""",(stamp,QEV.MAX_CALLS_PER_DAY-1))
        def claim_dns(addr):
            with closing(PG.connect(root)) as c,c.transaction():
                c.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                r=QEVRepository(c,dialect="postgresql")
                r.admission_lock()
                candidate=QEV._select_due(c,stamp,stale,addr,repository=r)
                if candidate is None:return False
                r.query("mx_claim",stamp,addr)
                return True
        with ThreadPoolExecutor(max_workers=2) as ex:
            assert list(ex.map(claim_dns,(addresses[0],addresses[0]))).count(True)==1;admission_checks+=1
        assert claim_dns(addresses[1]);admission_checks+=1
        def reserve_fixture(addr):
            with closing(PG.connect(root)) as c,c.transaction():
                c.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
                r=QEVRepository(c,dialect="postgresql")
                r.admission_lock()
                row=r.query("verification",addr).fetchone()
                if row["status"]!="mx_checking" or row["updated_at"]!=stamp:return "stale"
                if r.query("daily_used",day).fetchone()[0]>=QEV.MAX_CALLS_PER_DAY:
                    r.query("budget_queue","2026-12-25 00:05:00",stamp,addr)
                    return "budget"
                QEV._persist_api_reservation(c,addr,stamp,repository=r)
                return "reserved"
        with ThreadPoolExecutor(max_workers=2) as ex:
            assert sorted(ex.map(reserve_fixture,addresses))==["budget","reserved"];admission_checks+=1
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            assert repo.query("daily_used",day).fetchone()[0]==QEV.MAX_CALLS_PER_DAY;admission_checks+=1
            rows=[repo.query("verification",a).fetchone() for a in addresses]
            assert sorted(r["status"] for r in rows)==["queued","verifying"];admission_checks+=1
            assert sum(r["attempts"] for r in rows)==1;admission_checks+=1
            assert admin.execute("SELECT count(*) FROM crm_qev_api_audit WHERE email IN (%s,%s)",addresses).fetchone()[0]==1;admission_checks+=1
        assert all(reserve_fixture(a)=="stale" for a in addresses);admission_checks+=1
        with admin.transaction():
            admin.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:QEVRepository(admin,dialect="postgresql").admission_lock()
            except RuntimeError:admission_checks+=1
            else:raise AssertionError("Read-only admission lock accepted")
        with admin.transaction(force_rollback=True):
            QEVRepository(admin,dialect="postgresql").admission_lock()
            with closing(PG.connect(root)) as competitor:
                assert not competitor.execute("SELECT pg_try_advisory_xact_lock(%s)",(QEV_ADMISSION_LOCK,)).fetchone()[0];admission_checks+=1
        with closing(PG.connect(root)) as competitor:
            assert competitor.execute("SELECT pg_try_advisory_xact_lock(%s)",(QEV_ADMISSION_LOCK,)).fetchone()[0];admission_checks+=1
        print(json.dumps({"qev_admission_transaction_checks":admission_checks}),flush=True)
        # Original MX phase via a leased backend; DNS fixture must run
        # outside both the cache snapshot and the observation write.
        from psycopg.pq import TransactionStatus
        mx_phase_checks=0
        with closing(PG.connect(root)) as mx_conn:
            mx_conn.execute("SET search_path TO pg_catalog,p3_prospect,pg_temp")
            lease=_WorkerSession(mx_conn)
            with lease.transaction(read_only=True) as p:
                pid=p.execute("SELECT pg_backend_pid()").fetchone()[0]
            seen=[]
            def dns_fixture(addr):
                seen.append((addr,mx_conn.info.transaction_status,local.in_transaction))
                return ("ok",2)
            addr="first@mx-phase.example.invalid"
            with patch.object(QEV,"_now",return_value=datetime.fromisoformat("2026-12-25 10:00:00")):
                assert QEV._mx_session_phase(lease,addr,resolver=dns_fixture)=="ok";mx_phase_checks+=1
                assert QEV._mx_before_api(local,addr,resolver=dns_fixture)=="ok";mx_phase_checks+=1
                local.commit()
                assert seen==[(addr,TransactionStatus.IDLE,False)]*2;mx_phase_checks+=1
                assert QEV._mx_session_phase(lease,"second@mx-phase.example.invalid",resolver=dns_fixture)=="ok";mx_phase_checks+=1
                assert QEV._mx_before_api(local,"second@mx-phase.example.invalid",resolver=dns_fixture)=="ok";mx_phase_checks+=1
                local.commit()
                assert len(seen)==2;mx_phase_checks+=1
                with lease.transaction(read_only=True) as p:
                    assert p.execute("SELECT pg_backend_pid()").fetchone()[0]==pid;mx_phase_checks+=1
                    assert [tuple(r) for r in p.execute("SELECT email,domain,mx_status,source,provider_skipped FROM crm_qev_mx_audit WHERE domain=%s ORDER BY id",("mx-phase.example.invalid",))]==[tuple(r) for r in local.execute("SELECT email,domain,mx_status,source,provider_skipped FROM crm_qev_mx_audit WHERE domain=? ORDER BY id",("mx-phase.example.invalid",))];mx_phase_checks+=1
                    assert p.execute("SELECT count(*) FROM crm_qev_api_audit WHERE email=%s",(addr,)).fetchone()[0]==0;mx_phase_checks+=1
                original=QEV._persist_mx_observation
                def failed_write(repo,cache,audit):
                    original(repo,cache,audit)
                    raise RuntimeError("fixture observation rollback")
                with patch.object(QEV,"_persist_mx_observation",side_effect=failed_write):
                    try:QEV._mx_session_phase(lease,"rollback@mx-phase-rollback.example.invalid",resolver=dns_fixture)
                    except RuntimeError as exc:
                        assert str(exc)=="fixture observation rollback";mx_phase_checks+=1
                    else:raise AssertionError("Failed observation silently accepted")
                with lease.transaction(read_only=True) as p:
                    assert p.execute("SELECT count(*) FROM crm_qev_mx_domains WHERE domain=%s",("mx-phase-rollback.example.invalid",)).fetchone()[0]==0;mx_phase_checks+=1
                    assert p.execute("SELECT count(*) FROM crm_qev_mx_audit WHERE domain=%s",("mx-phase-rollback.example.invalid",)).fetchone()[0]==0;mx_phase_checks+=1
                assert mx_conn.info.transaction_status==TransactionStatus.IDLE;mx_phase_checks+=1
            lease._active=False
        print(json.dumps({"qev_mx_phase_boundary_checks":mx_phase_checks}),flush=True)
        result_phase_checks=0
        with closing(PG.connect(root)) as result_conn:
            result_conn.execute("SET search_path TO pg_catalog,p3_prospect,pg_temp")
            lease=_WorkerSession(result_conn)
            addr="result-phase@example.invalid"
            current="2026-12-25 12:00:00"
            with lease.transaction() as c:
                r=QEVRepository(c,dialect="postgresql")
                r.admission_lock()
                c.execute("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(%s,'mx_checking',%s)",(addr,current))
                local.execute("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(?,'mx_checking',?)",(addr,current))
                local.commit()
                sr=QEVRepository(local)
                sr.admission_lock()
                assert QEV._eligible_mx_claim(c,addr,"stale",current,repository=r) is None;result_phase_checks+=1
                assert QEV._eligible_mx_claim(local,addr,"stale",current,repository=sr) is None;result_phase_checks+=1
                policy=QEV._eligible_mx_claim(c,addr,current,current,repository=r)
                assert policy==QEV._eligible_mx_claim(local,addr,current,current,repository=sr) and not policy["has_attempt"];result_phase_checks+=1
                # Synthetic ledger reservation only; no provider transport.
                pg_id=QEV._persist_api_reservation(c,addr,current,repository=r)
                sq_id=QEV._persist_api_reservation(local,addr,current,repository=sr)
                local.commit()
            assert result_conn.info.transaction_status==TransactionStatus.IDLE and not local.in_transaction;result_phase_checks+=1
            with closing(PG.connect(root)) as observer:
                assert observer.execute("SELECT result FROM p3_prospect.crm_qev_api_audit WHERE id=%s",(pg_id,)).fetchone()[0]=="in_flight";result_phase_checks+=1
            with lease.transaction() as c:
                r=QEVRepository(c,dialect="postgresql")
                r.admission_lock()
                assert QEV._eligible_mx_claim(c,addr,current,current,repository=r) is None;result_phase_checks+=1
            args=(addr,pg_id,"retry","api_timeout",None,None,policy)
            with patch.object(QEV,"_now",return_value=datetime.fromisoformat(current)):
                original=QEV._persist_api_result
                def interrupted_result(*a,**kw):
                    original(*a,**kw)
                    raise RuntimeError("fixture result rollback")
                with patch.object(QEV,"_persist_api_result",side_effect=interrupted_result):
                    try:QEV._save_api_result_transaction(lease.transaction,*args,dialect="postgresql")
                    except RuntimeError as exc:
                        assert str(exc)=="fixture result rollback";result_phase_checks+=1
                    else:raise AssertionError("Result rollback did not propagate")
                with lease.transaction(read_only=True) as c:
                    r=QEVRepository(c,dialect="postgresql")
                    assert r.query("verification",addr).fetchone()["status"]=="verifying";result_phase_checks+=1
                    assert c.execute("SELECT result FROM crm_qev_api_audit WHERE id=%s",(pg_id,)).fetchone()[0]=="in_flight";result_phase_checks+=1
                    assert QEV._attempt_evidence(c,pg_id,repository=r) is None;result_phase_checks+=1
                QEV._save_api_result_transaction(lease.transaction,*args,dialect="postgresql")
                QEV._save_api_result_transaction(lambda:local,addr,sq_id,"retry","api_timeout",None,None,policy)
            with lease.transaction(read_only=True) as c:
                r=QEVRepository(c,dialect="postgresql")
                assert dict(r.query("verification",addr).fetchone())==dict(QEVRepository(local).query("verification",addr).fetchone());result_phase_checks+=1
                assert dict(QEV._attempt_evidence(c,pg_id,repository=r))==dict(QEV._attempt_evidence(local,sq_id));result_phase_checks+=1
                assert c.execute("SELECT count(*) FROM crm_qev_api_audit WHERE email=%s",(addr,)).fetchone()[0]==1;result_phase_checks+=1
            lease._active=False
        print(json.dumps({"qev_paid_result_boundary_checks":result_phase_checks}),flush=True)
        nocase_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            stamp="2026-12-26 10:00:00"
            addr="Case-Fixture@Example.Invalid"
            domain="MX-Fixture.Example.Invalid"
            assert report["p3_candidates"]["nocase_primary_keys"]==2;nocase_checks+=1
            both("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(?,?,?)",(addr,"queued",stamp))
            with patch.object(QEV,"_now",return_value=datetime.fromisoformat(stamp)):
                proof={"evidence":"fixture","evidence_id":"case","checked_at":stamp}
                QEV._mark_historical(admin,addr.lower(),proof,repository=repo)
                QEV._mark_historical(local,addr.lower(),proof)
            assert dict(repo.query("verification",addr.lower()).fetchone())==dict(sqrepo.query("verification",addr.lower()).fetchone());nocase_checks+=1
            assert repo.query("verification",addr.lower()).fetchone()["email"]==addr;nocase_checks+=1
            for r in (repo,sqrepo):
                r.query("mx_save",domain,"ok",2,stamp,"2027-01-02 00:00:00")
                r.query("mx_save",domain.lower(),"none",0,stamp,"2027-01-03 00:00:00")
            assert dict(repo.query("mx_cache",domain.lower(),stamp).fetchone())==dict(sqrepo.query("mx_cache",domain.lower(),stamp).fetchone());nocase_checks+=1
            assert admin.execute("SELECT count(*) FROM crm_qev_mx_domains WHERE lower(domain)=%s",(domain.lower(),)).fetchone()[0]==1;nocase_checks+=1
            import psycopg
            try:
                with admin.transaction():
                    repo.query("gate_queue_new",addr.lower(),stamp,stamp)
            except psycopg.errors.UniqueViolation:nocase_checks+=1
            else:raise AssertionError("PG accepted duplicate NOCASE key")
            try:sqrepo.query("gate_queue_new",addr.lower(),stamp,stamp)
            except sqlite3.IntegrityError:nocase_checks+=1
            else:raise AssertionError("SQLite accepted duplicate NOCASE key")
            assert admin.execute("SELECT count(*) FROM crm_qev_verifications WHERE lower(email)=%s",(addr.lower(),)).fetchone()[0]==1;nocase_checks+=1
        local.commit()
        print(json.dumps({"qev_nocase_primary_key_checks":nocase_checks}),flush=True)
        nocase_operation_checks=0
        with admin.transaction():
            admin.execute("SET LOCAL search_path TO pg_catalog,p3_prospect,pg_temp")
            repo=QEVRepository(admin,dialect="postgresql")
            sqrepo=QEVRepository(local)
            stamp="2026-12-27 10:00:00"
            due="2026-12-28 00:05:00"
            addr="MiXeD-Operation@Example.Invalid"
            other="mixed-operation@example.invalid"
            both("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(?,?,?)",(addr,"queued",stamp))
            for key,args in (
                ("verification",(other,)),("badge_row",(other,)),("seed_before",(other,)),
                ("recovery_original",(addr,)),("recovery_candidate_verdict",(addr,)),
                ("due_target",(stamp,stamp,other)),
            ):
                assert dict(repo.query(key,*args).fetchone())==dict(sqrepo.query(key,*args).fetchone());nocase_operation_checks+=1
            for key,args in (
                ("mx_claim",(stamp,other)),
                ("mx_result",("mx_retry","mx_dns_inconclusive",stamp,due,due,stamp,other)),
                ("gate_queue_existing",(stamp,stamp,addr)),
                ("mx_claim",(stamp,other)),
                ("pause_queue",(due,stamp,addr)),
                ("mx_claim",(stamp,other)),
                ("budget_queue",(due,stamp,addr)),
                ("mx_claim",(stamp,other)),
                ("api_claim",(stamp,other)),
                ("api_result",("passed","valid","fixture",1,0,0,0,None,stamp,due,None,None,stamp,other)),
            ):
                assert repo.query(key,*args).rowcount==sqrepo.query(key,*args).rowcount==1;nocase_operation_checks+=1
                assert dict(repo.query("verification",other).fetchone())==dict(sqrepo.query("verification",other).fetchone());nocase_operation_checks+=1
            # SQLite NOCASE folds ASCII only. Do not collapse distinct
            # non-ASCII case variants or rewrite the paid audit key.
            for address in ("Ä-case@example.invalid","ä-case@example.invalid"):
                both("INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES(?,?,?)",(address,"queued",stamp))
            for address in ("Ä-CASE@EXAMPLE.INVALID","ä-CASE@EXAMPLE.INVALID"):
                assert dict(repo.query("verification",address).fetchone())==dict(sqrepo.query("verification",address).fetchone());nocase_operation_checks+=1
            assert repo.query("verification","Ä-case@example.invalid").fetchone()["email"]!=repo.query("verification","ä-case@example.invalid").fetchone()["email"];nocase_operation_checks+=1
            both("INSERT INTO crm_qev_api_audit(email,requested_at,result) VALUES(?,?,?)",(addr,stamp,"passed"))
            assert not repo.query("attempts",other).fetchall() and not sqrepo.query("attempts",other).fetchall();nocase_operation_checks+=1
            def statistics(r):
                return [{k:v for k,v in dict(row).items() if k!="id"} for row in r.query("stats_results",stamp,due)]
            assert statistics(repo)==statistics(sqrepo);nocase_operation_checks+=1
            both("INSERT INTO customers(id,name,owner_user_id) VALUES(?,?,?)",("CASE-OUTBOX","CASE-OUTBOX",MS.ALEX_ID))
            both("INSERT INTO email_outbox(id,customer_id,to_addr,status,created_at) VALUES(?,?,?,?,?)",("EML-CASE-OUTBOX","CASE-OUTBOX",other,"awaiting_approval",stamp))
            assert other not in {r[0] for r in repo.query("seed_addresses",50)} and other not in {r[0] for r in sqrepo.query("seed_addresses",50)};nocase_operation_checks+=1
        local.commit()
        print(json.dumps({"qev_nocase_operation_checks":nocase_operation_checks}),flush=True)
    print(json.dumps({"prospect_score_checks":checks,"mapped_tables":report["ordinary_tables"],"production_rows":0,"external_calls":0}),flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bin",type=Path,required=True)
    p.add_argument("--schema-source",type=Path)
    args=p.parse_args()
    if not __debug__:p.error("Assertions required")
    with cluster(args.bin) as root,closing(PG.connect(root)) as admin:
        run(admin,root,args.schema_source)

if __name__=="__main__":main()
