"""Owner-only closure/exclusion governance for open Lanjing customers.

Permanent SQLite triggers protect all code paths including legacy importers,
autonomous workers and CLI SQL. Only an explicit human UI operation writes a
single-use transaction-bound approval. Data on already excluded accounts is
not changed by installing the triggers.
"""
from __future__ import annotations
import sqlite3
from datetime import datetime, timezone

TERMINAL_STATUSES=("不再开发","无效联系人","终止开发")
VERSION="lanjing-customer-open-protection-v1"

def install(conn:sqlite3.Connection)->None:
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn)=="postgresql":
        # Guard table/triggers live in versioned PG DDL installed via postgres_schema_installer.
        return
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS lanjing_human_account_decisions(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      customer_id TEXT NOT NULL REFERENCES customers(id),
      decision TEXT NOT NULL CHECK(decision IN ('exclude','merge','close')),
      actor TEXT NOT NULL, reason TEXT NOT NULL,
      approved_at TEXT NOT NULL DEFAULT (datetime('now')),
      consumed_at TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_lanjing_human_account_decisions
      ON lanjing_human_account_decisions(customer_id,decision,consumed_at);
    CREATE TRIGGER IF NOT EXISTS lanjing_guard_open_customer_exclusion
    BEFORE UPDATE ON customers
    WHEN OLD.excluded=0 AND COALESCE(OLD.merged_into,'')=''
      AND (
        (NEW.excluded=1 AND OLD.excluded=0)
        OR (COALESCE(OLD.merged_into,'')='' AND COALESCE(NEW.merged_into,'')<>'')
        OR (NEW.status IN ('不再开发','无效联系人','终止开发') AND COALESCE(OLD.status,'')<>COALESCE(NEW.status,''))
        OR (NEW.lifecycle_state IN ('do_not_contact','stopped')
            AND COALESCE(OLD.lifecycle_state,'') NOT IN ('do_not_contact','stopped'))
      )
      AND NOT EXISTS(
        SELECT 1 FROM lanjing_human_account_decisions h
        WHERE h.customer_id=OLD.id AND h.consumed_at IS NULL
          AND h.approved_at>=datetime('now','-5 minutes')
          AND (
            (h.decision='exclude' AND NEW.excluded=1)
            OR (h.decision='merge' AND COALESCE(NEW.merged_into,'')<>'')
            OR (h.decision='close' AND (NEW.status IN ('不再开发','无效联系人','终止开发')
                OR NEW.lifecycle_state IN ('do_not_contact','stopped')))
          )
      )
    BEGIN SELECT RAISE(ABORT,'CRM Open Customer: explicit human exclusion/closure approval required'); END;
    CREATE TRIGGER IF NOT EXISTS lanjing_guard_open_customer_delete
    BEFORE DELETE ON customers
    WHEN OLD.excluded=0 AND COALESCE(OLD.merged_into,'')=''
      AND NOT EXISTS(SELECT 1 FROM lanjing_human_account_decisions h
          WHERE h.customer_id=OLD.id AND h.decision='close'
            AND h.consumed_at IS NULL AND h.approved_at>=datetime('now','-5 minutes'))
    BEGIN SELECT RAISE(ABORT,'CRM Open Customer: human approval required for deletion'); END;
    """)

def approve_human(conn:sqlite3.Connection,customer_id:str,decision:str,*,actor:str,reason:str)->int:
    if decision not in {"exclude","merge","close"}:
        raise ValueError("unsupported human action")
    if actor not in {"web","owner_manual","human_authenticated"}:
        raise ValueError("Only human UI operators can approve CRM account exclusion")
    if not str(reason or "").strip():
        raise ValueError("A human-provided or UI-stated closure reason is required")
    row=conn.execute("SELECT excluded,merged_into FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not row:
        raise ValueError("customer not found")
    if row["excluded"] or row["merged_into"]:
        raise ValueError("already excluded or merged")
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn)=="postgresql":
        ins=conn.execute(
            """INSERT INTO lanjing_human_account_decisions(customer_id,decision,actor,reason)
               VALUES(?,?,?,?) RETURNING id""",
            (customer_id,decision,actor,reason.strip()[:1000]),
        )
        return int(ins.fetchone()[0])
    insert=conn.execute(
        """INSERT INTO lanjing_human_account_decisions(customer_id,decision,actor,reason)
           VALUES(?,?,?,?)""",(customer_id,decision,actor,reason.strip()[:1000]),
    )
    return int(insert.lastrowid)

def consume(conn:sqlite3.Connection,approval_id:int)->None:
    import database_access as DB_ACCESS
    now_expr=DB_ACCESS.sql_for(
        conn,sqlite="datetime('now')",
        pg="to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS')",
    )
    n=conn.execute(
       f"""UPDATE lanjing_human_account_decisions
          SET consumed_at={now_expr}
          WHERE id=? AND consumed_at IS NULL""",(approval_id,)
    ).rowcount
    if n!=1:raise RuntimeError("approval already consumed")

