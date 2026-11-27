"""M6-16 seed only clearly fictitious business records into Iris staging.

No real contact/customer imports and no actual email outbox, SMTP or AI calls.
Refuses any unknown row in scoped tables before writing, and uses one SQLite
transaction with reversible failure. Explicitly NOT a production migration.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from multi_sales_pilot_app import _safe_path
from multi_sales_pilot_provision import DEFAULT_PATH, FAKE_CUSTOMERS

CONTACTS=(
 ("PILOT-CON-I1","PILOT-IRIS-001","演示采购员 A","buyer-a@example.test","Purchasing"),
 ("PILOT-CON-I2","PILOT-IRIS-002","演示采购员 B","buyer-b@example.test","Purchasing"),
 ("PILOT-CON-O1","PILOT-OTHER-001","其他销售演示联系人","other@example.test","Purchasing"),
)
TASKS=(
 ("PILOT-TASK-I1","PILOT-IRIS-001","演示：核对 AO168 报价资料","usr_iris_pilot"),
 ("PILOT-TASK-I2","PILOT-IRIS-002","演示：准备客户产品介绍","usr_iris_pilot"),
 ("PILOT-TASK-O1","PILOT-OTHER-001","其他销售演示任务","usr_shadow_pilot"),
)
QUOTES=(
 ("PILOT-QUOTE-I1","PILOT-IRIS-001","AO-168（演示）",101.0),
 ("PILOT-QUOTE-I2","PILOT-IRIS-002","AO-1010（演示）",202.0),
 ("PILOT-QUOTE-O1","PILOT-OTHER-001","HALS-770（其他销售演示）",303.0),
)
EVENTS=(
 ("PILOT-EVENT-I1","PILOT-IRIS-001","演示沟通 A","虚构客户交流摘要"),
 ("PILOT-EVENT-I2","PILOT-IRIS-002","演示沟通 B","演示产品咨询记录"),
 ("PILOT-EVENT-O1","PILOT-OTHER-001","其他销售演示沟通","不可在 Iris 页面显示"),
)



def validate_existing_demo(conn:sqlite3.Connection)->bool:
    """Allow only a complete, untouched set of our four demo tables or none."""
    fields={
        "contacts":("id,customer_id,name,email,role",CONTACTS),
        "tasks":("id,customer_id,action,assigned_user_id",TASKS),
        "quotes":("id,customer_id,product_name,price",QUOTES),
        "events":("id,customer_id,subject,summary",EVENTS),
    }
    has_any=False
    for table,(columns,allowed) in fields.items():
        actual={tuple(row) for row in conn.execute("SELECT "+columns+" FROM "+table)}
        expected={tuple(row) for row in allowed}
        if actual:
            has_any=True
            if actual!=expected:
                raise RuntimeError("Unrecognized or modified demo "+table)
    if has_any:
        for table,(columns,allowed) in fields.items():
            actual={tuple(row) for row in conn.execute("SELECT "+columns+" FROM "+table)}
            if actual!={tuple(row) for row in allowed}:
                raise RuntimeError("Incomplete demo staging data")
    return has_any


def seed(path=DEFAULT_PATH):
    path=_safe_path(str(path))
    if path!=Path(DEFAULT_PATH).resolve():
        raise ValueError("Only the fixed Iris staging DB may be seeded")
    with closing(sqlite3.connect(path,timeout=8)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Staging DB corrupt")
        # Explicit allow-list: no invisible customer data, no real contacts,
        # no real outbound and no unrecognized worker results.
        expected={x[0]:x[3] for x in FAKE_CUSTOMERS}
        observed=dict(conn.execute("SELECT id,owner_user_id FROM customers"))
        if observed!=expected:
            raise RuntimeError("Non-demo customer detected; refuse demo seeding")
        if conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]:
            raise RuntimeError("Staging outbox must be empty")
        specs={
          "contacts":({x[0] for x in CONTACTS},"id"),
          "tasks":({x[0] for x in TASKS},"id"),
          "quotes":({x[0] for x in QUOTES},"id"),
          "events":({x[0] for x in EVENTS},"id"),
        }
        for table,(allowed,column) in specs.items():
            actual={r[0] for r in conn.execute("SELECT "+column+" FROM "+table)}
            if actual-allowed:
                raise RuntimeError(f"Unexpected {table} data in staging")
        try:
            for cid,customer,name,email,role in CONTACTS:
                conn.execute(
                    """INSERT OR IGNORE INTO contacts(id,customer_id,name,email,role,
                                                     email_status)
                       VALUES(?,?,?,?,?,'unverified')""",
                    (cid,customer,name,email,role))
            for tid,customer,action,owner in TASKS:
                conn.execute(
                    """INSERT OR IGNORE INTO tasks(
                       id,customer_id,action,status,task_type,assigned_user_id,
                       due_date,next_worker_at)
                       VALUES(?, ?,?,'open','demo_readonly',?,
                              '2030-01-01 09:00:00','2030-01-01 09:00:00')""",
                    (tid,customer,action,owner))
            for qid,customer,product,price in QUOTES:
                conn.execute(
                    """INSERT OR IGNORE INTO quotes(
                       id,customer_id,product_name,price,currency,incoterm,note)
                       VALUES(?,?,?,?,'USD','FOB','虚构展示报价，非商业要约')""",
                    (qid,customer,product,price))
            for event_id,customer,subject,summary in EVENTS:
                conn.execute(
                    """INSERT OR IGNORE INTO events(
                       id,customer_id,channel,direction,subject,summary)
                       VALUES(?,?,'email','in',?,?)""",
                    (event_id,customer,subject,summary))
            for table,(allowed,_) in specs.items():
                actual={r[0] for r in conn.execute("SELECT id FROM "+table)}
                if actual!=allowed:
                    raise RuntimeError(f"Demo records for {table} differ from manifest")
            if conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]:
                raise RuntimeError("Forbidden demo outbox present")
            validate_existing_demo(conn)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return {
            "ok":True,"only_demo_records":True,"mail_outbox_count":0,
            "customers":len(FAKE_CUSTOMERS),
            "contacts":len(CONTACTS),"tasks":len(TASKS),
            "quotes":len(QUOTES),"events":len(EVENTS),
            "iris_owner_id":"usr_iris_pilot",
            "iris_visible_records_per_module":2,
        }
