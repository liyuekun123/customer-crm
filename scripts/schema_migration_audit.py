#!/usr/bin/env python3
"""Read-only catalog audit or fresh temporary migration rehearsal."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import schema_version_manager as M
import sqlite_connection_policy as P


def rehearsal():
    os.environ["CRM_TEST_MODE"]="1"
    with tempfile.TemporaryDirectory(prefix="crm-schema-rehearsal-") as tmp:
        path=Path(tmp)/"fixture.db"
        os.environ["CRM_DB"]=str(path)
        import db
        with closing(db.get_conn(str(path))) as c:
            db.init_db(c)
            c.execute("INSERT INTO customers(id,name) VALUES('CUS-SYNTHETIC','Synthetic')")
            c.commit()
            before=M.audit(c)
            registry=M.rehearsal_registry()
            review=M.plan(c,registry)
        preview=M.apply_rehearsal(path,registry,expected_plan_sha256=review["plan_sha256"],dry_run=True)
        with closing(P.read_only(path)) as c:
            assert M.audit(c)==before
        result=M.apply_rehearsal(path,registry,expected_plan_sha256=review["plan_sha256"])
        with closing(P.read_only(path)) as c:
            assert c.execute("SELECT name FROM customers WHERE id='CUS-SYNTHETIC'").fetchone()[0]=="Synthetic"
            after=M.audit(c)
            final=M.plan(c,registry)
        repeat=M.apply_rehearsal(path,registry,expected_plan_sha256=final["plan_sha256"])
        assert not repeat["applied_versions"]
        return {"before":before,"preview":preview,"applied":result,"after":after,"repeated":repeat,
                "business_fixture_unchanged":True}


def audit_path(path):
    with closing(P.read_only(path,rows=True,timeout=5)) as c:
        import migrate
        with P.read_snapshot(c):
            report=M.audit(c)
            report["missing_legacy_columns"]=migrate.ensure_wanted_columns(c,check_only=True)
            report["missing_legacy_tables"]=migrate.missing_expected_tables(c)
            if Path(path).resolve()==(ROOT/"server/data/lanjing_crm.db").resolve():
                report["production_review"]=M.production_review(c)
            # Compare exact catalog SQL against historical replay. Matching
            # structure is not evidence of when/how scripts executed.
            with closing(sqlite3.connect(":memory:")) as expected:
                for migration in M.rehearsal_registry():
                    for stmt in M.statements(migration.sql):
                        M._exec_additive(expected,stmt)
                actual={r[1]:r for r in M.catalog(c)}
                reference=M.catalog(expected)
                report["historical_replay_comparison"]={
                    "exact_catalog_matches":sum(actual.get(r[1])==r for r in reference),
                    "expected_objects":len(reference),
                    "different_or_missing":[r[1] for r in reference if actual.get(r[1])!=r],
                    "historical_execution_proven":False}
            return report


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    sub=ap.add_subparsers(dest="action",required=True)
    a=sub.add_parser("audit");a.add_argument("--db",type=Path,required=True)
    sub.add_parser("rehearse")
    args=ap.parse_args()
    if not __debug__:ap.error("assertions must be enabled")
    print(json.dumps(audit_path(args.db) if args.action=="audit" else rehearsal(),ensure_ascii=False,indent=2))
