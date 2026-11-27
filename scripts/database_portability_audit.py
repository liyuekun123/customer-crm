#!/usr/bin/env python3
"""Static SQL dialect inventory and schema-only catalog comparison.

Counts describe candidate literals, not runtime frequencies or an exhaustive
SQL parser. No business data is read/copied from production.
"""
import ast
from collections import Counter, defaultdict
from contextlib import closing
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
PATTERNS={
    "pragma":r"\bPRAGMA\b","fts":r"\bFTS[345]\b|\bMATCH\s+\?|\bbm25\s*\(",
    "insert_or":r"\bINSERT\s+OR\s+(?:IGNORE|REPLACE|ABORT|FAIL|ROLLBACK)\b",
    "rowid":r"\browid\b|\blast_insert_rowid\s*\(",
    "date":r"\b(?:strftime|datetime|date|julianday|unixepoch)\s*\(",
    "json":r"\bjson_(?:extract|each|tree|valid|set|remove|type)\s*\(",
    "catalog":r"\bsqlite_(?:master|schema)\b","qmark":r"\?",
    "upsert":r"\bON\s+CONFLICT\b","begin_immediate":r"\bBEGIN\s+IMMEDIATE\b",
    "collation":r"\bCOLLATE\s+NOCASE\b","glob":r"\bGLOB\b","group_concat":r"\bgroup_concat\s*\(",
}


def inventory():
    hits=Counter();files=defaultdict(set);modules=Counter()
    tracked=subprocess.check_output(["git","ls-files","server"],cwd=ROOT,text=True).splitlines()
    paths=[ROOT/p for p in tracked if p.endswith(".py") and not Path(p).name.startswith("test_")]
    for p in paths:
        tree=ast.parse(p.read_text())
        for n in ast.walk(tree):
            if not isinstance(n,ast.Constant) or not isinstance(n.value,str):continue
            if not re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|PRAGMA|BEGIN|DROP)\b",n.value,re.I):continue
            for k,pattern in PATTERNS.items():
                if re.search(pattern,n.value,re.I):
                    hits[k]+=1;files[k].add(p.name);modules[p.name]+=1
    return {"tracked_python":len(paths),"categories":{k:{"literals":hits[k],"files":len(files[k])} for k in PATTERNS},
            "top_modules":modules.most_common(20)}


def catalog(conn):
    kinds={r[1]:r[2] for r in conn.execute("PRAGMA main.table_list") if r[0]=="main" and not r[1].startswith("sqlite_")}
    objects={r[1]:(r[0],r[2],r[3]) for r in conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'")}
    return kinds,objects


def delta():
    from sqlite_connection_policy import read_only,read_snapshot
    with closing(read_only(ROOT/"server/data/lanjing_crm.db",timeout=5)) as conn:
        with read_snapshot(conn):pk,po=catalog(conn)
    os.environ["CRM_TEST_MODE"]="1"
    with tempfile.TemporaryDirectory(prefix="crm-portability-fixture-") as tmp:
        fixture=Path(tmp)/"fixture.db"
        os.environ["CRM_DB"]=str(fixture)
        import db
        with closing(db.get_conn(str(fixture))) as conn:
            db.init_db(conn)
            fk,fo=catalog(conn)
    missing=sorted(set(pk)-set(fk));extra=sorted(set(fk)-set(pk))
    common=set(po)&set(fo)
    return {"production_table_kinds":dict(Counter(pk.values())),"fixture_table_kinds":dict(Counter(fk.values())),
            "production_only_tables":missing,"fixture_only_tables":extra,
            "common_objects_exact_sql":sum(po[n]==fo[n] for n in common),
            "common_objects_different_sql":sum(po[n]!=fo[n] for n in common),
            "common_objects_different_names":sorted(n for n in common if po[n]!=fo[n]),
            "production_only_object_names":sorted(set(po)-set(fo)),
            "production_only_object_counts":dict(Counter(po[n][0] for n in set(po)-set(fo))),
            "note":"Raw definitions require semantic comparison; only catalog metadata used."}


if __name__=="__main__":
    print(json.dumps({"static":inventory(),"catalog_delta":delta()},ensure_ascii=False,indent=2))
