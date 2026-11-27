#!/usr/bin/env python3
"""Bounded, read-only value compatibility audit; aggregate counts only.

Never returns source values, copies rows or opens production writable.
A partial/expired scan cannot certify migration readiness.
"""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

ROOT=Path(__file__).resolve().parents[1]


def ident(s):return '"'+s.replace('"','""')+'"'


def audit(conn,*,seconds=20):
    deadline=time.monotonic()+seconds
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    conn.set_progress_handler(lambda:int(time.monotonic()>=deadline),10000)
    done=[];issues=[];totals=Counter();stopped=None
    try:
        tables=sorted(r[1] for r in conn.execute("PRAGMA main.table_list")
            if r[0]=="main" and r[2]=="table" and not r[1].startswith("sqlite_"))
        for table in tables:
            if time.monotonic()>=deadline:
                stopped=table;break
            cols=conn.execute("PRAGMA table_xinfo("+ident(table)+")").fetchall()
            metrics=[("rows",None,"COUNT(*)")]
            for _,col,typ,notnull,_,pk,hidden in cols:
                if hidden:raise ValueError("Hidden column requires separate review")
                q=ident(col)
                allowed={"TEXT":"('text','null')","INTEGER":"('integer','null')","REAL":"('integer','real','null')"}[typ.upper()]
                metrics.append(("storage_class",col,f"COALESCE(SUM(CASE WHEN typeof({q}) NOT IN {allowed} THEN 1 ELSE 0 END),0)"))
                if pk or notnull:
                    metrics.append(("required_null",col,f"COALESCE(SUM(CASE WHEN {q} IS NULL THEN 1 ELSE 0 END),0)"))
                if typ.upper()=="TEXT":
                    metrics.append(("text_nul",col,f"COALESCE(SUM(CASE WHEN typeof({q})='text' AND instr({q},char(0))>0 THEN 1 ELSE 0 END),0)"))
                if typ.upper()=="REAL":
                    metrics.append(("real_nonfinite_or_precision",col,f"COALESCE(SUM(CASE WHEN typeof({q})='integer' AND ({q}>9007199254740992 OR {q}<-9007199254740992) OR typeof({q})='real' AND abs({q})>1.7976931348623157e308 THEN 1 ELSE 0 END),0)"))
            try:
                values=conn.execute("SELECT "+",".join(x[2] for x in metrics)+" FROM "+ident(table)).fetchone()
            except sqlite3.OperationalError as exc:
                if getattr(exc,"sqlite_errorcode",None)!=sqlite3.SQLITE_INTERRUPT:raise
                stopped=table;break
            done.append(table)
            for (kind,col,_),value in zip(metrics,values):
                totals[kind]+=value
                if col is not None and value:issues.append({"table":table,"column":col,"kind":kind,"count":value})
        return {"tables_expected":len(tables),"tables_scanned":len(done),"complete":len(done)==len(tables),
                "stopped_before":stopped,"totals":dict(totals),"issues":issues,
                "checks_not_covered":["invalid UTF-8","check constraint equivalence","text date/json semantics","foreign keys and unique/collation semantics","sequence high-water and rowid ordering"],
                "read_only":True}
    finally:
        conn.set_progress_handler(None,0)
        conn.rollback()


def sequence_audit(conn):
    """Aggregate high-water audit; never returns existing sequence values."""
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    try:
        tables=[r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' AND upper(sql) LIKE '%AUTOINCREMENT%'")]
        result=Counter(tables=len(tables))
        for table in tables:
            cols=conn.execute("PRAGMA table_xinfo("+ident(table)+")").fetchall()
            pk=[r[1] for r in cols if r[5]]
            if len(pk)!=1:result["unsupported_pk"]+=1;continue
            row=conn.execute("SELECT seq,typeof(seq) FROM sqlite_sequence WHERE name=?",(table,)).fetchall()
            maximum=conn.execute("SELECT max("+ident(pk[0])+") FROM "+ident(table)).fetchone()[0]
            if not row:
                result["missing_sequence"]+=1
                if maximum is not None:result["missing_nonempty_sequence"]+=1
                continue
            if len(row)!=1 or row[0][1]!="integer":
                result["invalid_sequence"]+=1;continue
            seq=row[0][0]
            if seq<max(maximum or 0,0):result["below_high_water"]+=1
            elif seq>=9223372036854775807:result["exhausted"]+=1
            else:result["valid_sequence"]+=1
            if maximum is None or seq>maximum:result["requires_preserve_deleted_high_water"]+=1
        return dict(result)
    finally:conn.rollback()


def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument("--seconds",type=int,default=20);a=ap.parse_args()
    if not 1<=a.seconds<=30:ap.error("seconds must be 1..30")
    p=(ROOT/"server/data/lanjing_crm.db").resolve()
    with closing(sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=3)) as c:
        report=audit(c,seconds=a.seconds)
        report["sequence_audit"]=sequence_audit(c)
        print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=="__main__":main()
