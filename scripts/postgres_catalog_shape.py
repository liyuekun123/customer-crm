"""Schema-only production catalog shape rehearsal; no business rows.

Ordinary tables, column types, nullability and PK ordering only. NOT the
complete target DDL. Foreign keys/defaults/checks/indexes/triggers and SQLite
runtime semantics require separately reviewed mappings before any real load.
"""
from collections import Counter, defaultdict
import hashlib
import json
import re
from contextlib import closing
from pathlib import Path
import sqlite3

ROOT=Path(__file__).resolve().parents[1]
TYPES={"TEXT":"text","INTEGER":"bigint","REAL":"double precision"}


def source_catalog(*,source_path=None):
    p=Path(source_path) if source_path is not None else ROOT/"server/data/lanjing_crm.db"
    def quote(s):return '"'+s.replace('"','""')+'"'
    with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.execute("PRAGMA query_only=ON");c.execute("BEGIN")
        tables=sorted(r[1] for r in c.execute("PRAGMA main.table_list")
            if r[0]=="main" and r[2]=="table" and not r[1].startswith("sqlite_"))
        data={};stats=Counter();details={"indexes":[],"fks":[],"defaults":[],"table_ddl":{},"special_indexes":[],"nocase_primary_keys":[]}
        for t in tables:
            cols=c.execute("PRAGMA table_xinfo("+quote(t)+")").fetchall()
            if any(r[6] for r in cols):raise RuntimeError("Generated/hidden column requires mapping")
            data[t]=[{"name":r[1],"type":TYPES[r[2].upper()],"pk":r[5],
                       "notnull":bool(r[3])} for r in cols]
            stats["columns"]+=len(cols)
            stats["declared_nullable_pk_columns"]+=sum(bool(r[5]) and not r[3] for r in cols)
            stats["defaults"]+=sum(r[4] is not None for r in cols)
            for r in cols:
                if r[4] is not None:details["defaults"].append((t,r[1],TYPES[r[2].upper()],r[4]))
            fks=c.execute("PRAGMA foreign_key_list("+quote(t)+")").fetchall()
            stats["fk_column_refs"]+=len(fks)
            by_id=defaultdict(list)
            for r in fks:by_id[r[0]].append(r)
            for group in by_id.values():details["fks"].append((t,sorted(group,key=lambda r:r[1])))
            for r in c.execute("PRAGMA index_list("+quote(t)+")"):
                if r[3]=="pk":
                    x=[v for v in c.execute("PRAGMA index_xinfo("+quote(r[1])+")") if v[5]]
                    if any(v[4].upper()=="NOCASE" for v in x):
                        if len(x)!=1 or x[0][1]<0 or x[0][4].upper()!="NOCASE":
                            raise RuntimeError("Unsupported NOCASE primary key requires review")
                        details["nocase_primary_keys"].append((t,x[0][2]))
                        stats["nocase_primary_keys"]+=1
                if r[3]!="pk":
                    stats["non_pk_indexes"]+=1
                    x=[v for v in c.execute("PRAGMA index_xinfo("+quote(r[1])+")") if v[5]]
                    if not r[4] and all(v[1]>=0 and v[4].upper()=="BINARY" for v in x):
                        details["indexes"].append((t,r[1],bool(r[2]),[(v[2],bool(v[3])) for v in x]))
                    else:
                        index_ddl=c.execute("SELECT sql FROM sqlite_schema WHERE name=?",(r[1],)).fetchone()[0]
                        details["special_indexes"].append((t,r[1],bool(r[2]),[(v[2],bool(v[3]),v[4]) for v in x],bool(r[4]),index_ddl))
                if r[4]:stats["partial_indexes"]+=1
            ddl=c.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?",(t,)).fetchone()[0]
            details["table_ddl"][t]=ddl
            stats["autoincrement_tables"]+=int("AUTOINCREMENT" in ddl.upper())
        trigger_rows=[tuple(r) for r in c.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' ORDER BY name")]
        stats["triggers"]=len(trigger_rows)
        details["trigger_digest"]=hashlib.sha256(json.dumps(trigger_rows,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
        c.rollback()
        return data,dict(stats),details


def verify_shape(conn,*,extended=False,schema="catalog_shape_only",keep=False,source_path=None,allow_existing=False):
    from psycopg import sql
    data,stats,details=source_catalog(source_path=source_path)
    with conn.transaction():
        stmt="CREATE SCHEMA IF NOT EXISTS {}" if allow_existing else "CREATE SCHEMA {}"
        conn.execute(sql.SQL(stmt).format(sql.Identifier(schema)))
        for table,cols in data.items():
            fields=[sql.SQL("{} {}{}").format(sql.Identifier(x["name"]),sql.SQL(x["type"]),
                sql.SQL(" NOT NULL" if x["notnull"] else "")) for x in cols]
            pk=sorted((x for x in cols if x["pk"]),key=lambda x:x["pk"])
            if pk:fields.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(",").join(sql.Identifier(x["name"]) for x in pk)))
            conn.execute(sql.SQL("CREATE TABLE {}.{} ({})").format(sql.Identifier(schema),
                sql.Identifier(table),sql.SQL(",").join(fields)))
        rows=conn.execute("""SELECT table_name,column_name,data_type,is_nullable
            FROM information_schema.columns WHERE table_schema=%s
            ORDER BY table_name,ordinal_position""",(schema,)).fetchall()
        expected=[(t,x["name"],x["type"],"NO" if x["notnull"] or x["pk"] else "YES")
                  for t,cols in data.items() for x in cols]
        assert [tuple(r) for r in rows]==expected
        keys=conn.execute("""SELECT k.table_name,k.column_name,k.ordinal_position
            FROM information_schema.key_column_usage k
            JOIN information_schema.table_constraints t ON t.constraint_schema=k.constraint_schema
              AND t.constraint_name=k.constraint_name AND t.table_name=k.table_name
            WHERE k.table_schema=%s AND t.constraint_type='PRIMARY KEY'
            ORDER BY k.table_name,k.ordinal_position""",(schema,)).fetchall()
        expected_pk=[(t,x["name"],x["pk"]) for t,cols in data.items() for x in sorted(cols,key=lambda x:x["pk"]) if x["pk"]]
        assert [tuple(r) for r in keys]==expected_pk
        mapped=verify_constraints(conn,schema,data,details)
        additional={}
        if extended:
            from postgres_schema_p3 import install_remaining
            additional=install_remaining(conn,schema,data,details)
            assert additional.get("nocase_primary_keys",0)==stats.get("nocase_primary_keys",0)
            assert additional["special_indexes"]+mapped["mapped"]["plain_indexes"]==stats["non_pk_indexes"]
            assert additional["utc_text_defaults"]+mapped["mapped"]["literal_defaults"]==stats["defaults"]
            assert additional["identity_columns"]==stats["autoincrement_tables"]
            assert conn.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema=%s AND is_identity='YES'",(schema,)).fetchone()[0]==additional["identity_columns"]
            assert conn.execute("SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN (SELECT oid FROM pg_class WHERE relnamespace=(SELECT oid FROM pg_namespace WHERE nspname=%s))",(schema,)).fetchone()[0]==additional["target_triggers"]
        if not keep:conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    return {"ordinary_tables":len(data),"columns":len(rows),"primary_key_columns":len(keys),
            "column_shape_and_pk_match":True,"production_rows_loaded":0,"source_inventory":stats,
            "candidate_constraints":mapped,"p3_candidates":additional,
            "remaining_unmapped":{
                "non_pk_indexes":stats["non_pk_indexes"]-mapped["mapped"].get("plain_indexes",0)-additional.get("special_indexes",0),
                "fk_column_refs":stats["fk_column_refs"]-mapped["mapped"].get("fk_column_refs",0),
                "defaults":stats["defaults"]-mapped["mapped"].get("literal_defaults",0)-additional.get("utc_text_defaults",0),
                "autoincrement_tables":stats["autoincrement_tables"]-additional.get("identity_columns",0),"triggers":stats["triggers"]-additional.get("source_trigger_contracts",0),
                "declared_nullable_pk_columns_for_data_audit":stats["declared_nullable_pk_columns"]},
            "complete_schema_mapping":False}

def verify_constraints(conn,schema,data,details):
    """Create only explicit, understood candidates in the empty PG schema."""
    from psycopg import sql, Error
    def obj(table):return sql.Identifier(schema,table)
    def ident(name):return sql.Identifier(name)
    def name(prefix,*parts):
        return prefix+hashlib.sha256(repr(parts).encode()).hexdigest()[:24]
    mapped=Counter();refused=Counter()
    for table,index,unique,columns in details["indexes"]:
        idx=name("idx_",table,index)
        stmt=sql.SQL("CREATE {}INDEX {} ON {} ({})").format(
            sql.SQL("UNIQUE " if unique else ""),ident(idx),obj(table),
            sql.SQL(",").join(sql.SQL("{} {}").format(ident(c),sql.SQL("DESC NULLS LAST" if desc else "ASC NULLS FIRST")) for c,desc in columns))
        with conn.transaction():conn.execute(stmt)
        r=conn.execute("""SELECT i.indisunique,i.indisvalid,i.indnkeyatts
            FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=%s AND c.relname=%s""",(schema,idx)).fetchone()
        assert tuple(r)==(unique,True,len(columns))
        indexed=conn.execute("""SELECT a.attname,(i.indoption[k.pos-1] & 1)<>0
            FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum,pos)
            JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
            WHERE n.nspname=%s AND c.relname=%s ORDER BY k.pos""",(schema,idx)).fetchall()
        assert [tuple(v) for v in indexed]==columns
        mapped["plain_indexes"]+=1
        mapped["unique_indexes"]+=int(unique)
    actions={"NO ACTION":"NO ACTION","CASCADE":"CASCADE","SET NULL":"SET NULL",
             "SET DEFAULT":"SET DEFAULT","RESTRICT":"RESTRICT"}
    for table,group in details["fks"]:
        target=group[0][2]
        to=[r[4] for r in group]
        if not all(to):
            to=[x["name"] for x in sorted(data[target],key=lambda x:x["pk"]) if x["pk"]]
        if len(to)!=len(group) or target not in data or group[0][7]!="NONE":
            refused["fk_shape"]+=len(group);continue
        key=name("fk_",table,group[0][0])
        stmt=sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} FOREIGN KEY ({}) REFERENCES {} ({}) ON UPDATE {} ON DELETE {}").format(
            obj(table),ident(key),sql.SQL(",").join(ident(r[3]) for r in group),obj(target),
            sql.SQL(",").join(ident(c) for c in to),sql.SQL(actions[group[0][5]]),sql.SQL(actions[group[0][6]]))
        try:
            with conn.transaction():conn.execute(stmt)
        except Error as exc:
            if exc.sqlstate not in ("42830","42804","42703","42P01"):raise
            refused["fk_sqlstate_"+str(exc.sqlstate)]+=len(group)
            continue
        r=conn.execute("""SELECT convalidated,array_length(conkey,1)
            FROM pg_constraint WHERE conname=%s AND connamespace=(SELECT oid FROM pg_namespace WHERE nspname=%s)""",(key,schema)).fetchone()
        assert tuple(r)==(True,len(group))
        action_code={"NO ACTION":"a","CASCADE":"c","SET NULL":"n","SET DEFAULT":"d","RESTRICT":"r"}
        actual=conn.execute("""SELECT a.attname,b.attname,co.confupdtype,co.confdeltype
            FROM pg_constraint co
            CROSS JOIN LATERAL unnest(co.conkey,co.confkey) WITH ORDINALITY AS k(src,dst,pos)
            JOIN pg_attribute a ON a.attrelid=co.conrelid AND a.attnum=k.src
            JOIN pg_attribute b ON b.attrelid=co.confrelid AND b.attnum=k.dst
            WHERE co.conname=%s AND co.connamespace=(SELECT oid FROM pg_namespace WHERE nspname=%s)
            ORDER BY k.pos""",(key,schema)).fetchall()
        assert [tuple(v) for v in actual]==[(r[3],dest,action_code[r[5]],action_code[r[6]]) for r,dest in zip(group,to)]
        mapped["fk_constraints"]+=1
        mapped["fk_column_refs"]+=len(group)
    for table,column,typ,raw in details["defaults"]:
        if re.fullmatch(r"'(?:[^']|'')*'",raw):
            value=raw[1:-1].replace("''","'")
            if typ!="text":refused["default_type_conversion"]+=1;continue
        elif re.fullmatch(r"-?\d+(?:\.\d+)?",raw):
            if typ=="text":refused["default_text_coercion"]+=1;continue
            if typ=="bigint" and "." in raw:refused["default_integer_affinity"]+=1;continue
            value=int(raw) if typ=="bigint" else float(raw)
        else:
            refused["default_expression"]+=1;continue
        stmt=sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT {}").format(obj(table),ident(column),sql.Literal(value))
        with conn.transaction():conn.execute(stmt)
        mapped["literal_defaults"]+=1
    actual=conn.execute("""SELECT count(*) FROM information_schema.columns
        WHERE table_schema=%s AND column_default IS NOT NULL""",(schema,)).fetchone()[0]
    assert actual==mapped["literal_defaults"]
    return {"mapped":dict(mapped),"refused":dict(refused),
            "note":"Empty-schema DDL candidates; actual value/constraint/ordering parity not proven"}
