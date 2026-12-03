"""Read-only historical classification. No live correction or schema write."""
import argparse
import json
import sqlite3
from pathlib import Path
import provider_efficiency_guard as G

def report(conn, since, *, repository=None):
    rows=G.audit_rows(conn,since=since,repository=repository)
    changed=[{k:r[k] for k in ("id","customer_id","task_name","started_at","raw_status","status","receipt_source","receipt_id")} for r in rows if r["raw_status"]!=r["status"]]
    return {"read_only":True,"since":since,"summary":G.audit_counts(rows),"classification_changes":changed,
            "counter_repair":"not inferred; exact before/after and task-level evidence required"}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True)
    p.add_argument("--since",required=True)
    a=p.parse_args()
    with sqlite3.connect(Path(a.db).resolve().as_uri()+"?mode=ro",uri=True) as conn:
        conn.execute("PRAGMA query_only=ON")
        print(json.dumps(report(conn,a.since),ensure_ascii=False,indent=2))

if __name__=="__main__":main()
