"""Operational V2.1 scores: same synthetic evidence on both actual engines."""
import argparse
from contextlib import closing
from datetime import date,timedelta
import json
from pathlib import Path
import secrets
from unittest.mock import patch

from postgres_isolated_rehearsal import cluster,PG
from postgres_catalog_shape import verify_shape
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
        fixtures(admin,"%s")
    checks=0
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
