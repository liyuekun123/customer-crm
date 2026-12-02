"""P3-3A explicit port for shared directory and employee business writes.

SQLite is the only production entry. PG callers must explicitly supply a
repository on an authenticated rehearsal transaction. No generic translation.
"""
import database_access as DB_ACCESS
from fastapi import HTTPException
from db import IdGen, now_str
import services as AUDIT

FIELDS={
    "contacts":frozenset("id customer_id name role email phone whatsapp notes level is_primary is_fallback is_do_not_send".split()),
    "quotes":frozenset("id customer_id product_code product_name price currency unit qty moq packing incoterm destination valid_until note opportunity_id created_at".split()),
    "tasks":frozenset("id customer_id action due_date priority note kind status created_at updated_at is_send assigned_user_id created_by_user_id worker_state".split()),
    "change_log":frozenset("entity entity_id field old_value new_value actor reason worker_run_id evidence_json changed_at".split()),
}
PREFIXES={"contacts":"CON","quotes":"QUO","tasks":"TSK"}
ASCII_SORT="translate(c.name, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') COLLATE \"C\" NULLS FIRST"


class BusinessRepository:
    def __init__(self,conn,*,dialect=None):
        actual=DB_ACCESS.db_dialect(conn)
        if dialect is None or (dialect=="sqlite" and actual=="postgresql"):
            dialect=actual
        if dialect not in ("sqlite","postgresql"):raise ValueError("Unsupported database dialect")
        self.conn=conn
        self.dialect=dialect
        self.marker="?" if dialect=="sqlite" else "%s"
        if dialect=="postgresql":
            from postgres_rehearsal_adapter import require_transaction
            require_transaction(conn)

    def _query(self,sqlite_sql,pg_sql,args=()):
        return self.conn.execute(sqlite_sql if self.dialect=="sqlite" else pg_sql,args)

    def actor(self,uid,*,write=False):
        if self.dialect=="postgresql" and not getattr(self.conn,"_is_pg_compat",False):
            if self.conn.execute("SELECT session_user::text").fetchone()[0]!=uid:
                raise HTTPException(403,"Employee identity does not match authenticated database login")
        row=self._query("SELECT id,username,display_name,role,status FROM crm_users WHERE id=?",
                        "SELECT id,username,display_name,role,status FROM crm_users WHERE id=%s",(uid,)).fetchone()
        if not row or row["status"]!="active" or (write and row["role"] not in ("sales","admin")):
            raise HTTPException(403,"正式员工身份未激活")
        return {k:row[k] for k in ("id","username","display_name","role")}

    def active_owner(self,uid,cid,*,update=False):
        self.actor(uid,write=True)
        row=self._query("SELECT owner_user_id FROM customers WHERE id=?",
                        "SELECT owner_user_id FROM customers WHERE id=%s",(cid,)).fetchone()
        if not row:raise HTTPException(404,"客户不存在")
        if row[0]!=uid:raise HTTPException(403,"此客户归属其他员工；可查看但不可修改")
        if self.dialect=="postgresql":
            # serialize with ownership transfer; require a current owner after lock
            locked=self.conn.execute("SELECT owner_user_id FROM customers WHERE id=%s "+("FOR UPDATE" if update else "FOR SHARE"),(cid,)).fetchone()
            if not locked or locked[0]!=uid:raise HTTPException(409,"客户归属已变化")

    def directory(self,limit,offset):
        source="""SELECT c.id,c.name,c.country,c.owner_user_id,
             COALESCE(u.display_name,'未分配') AS owner_name,c.excluded
             FROM customers c LEFT JOIN crm_users u ON u.id=c.owner_user_id"""
        rows=self._query(source+" ORDER BY c.name COLLATE NOCASE,c.id LIMIT ? OFFSET ?",
                         source+" ORDER BY "+ASCII_SORT+",c.id COLLATE \"C\" LIMIT %s OFFSET %s",(limit,offset))
        items=[dict(r) for r in rows]
        return items,self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]

    def quotes(self,cid):
        source="SELECT q.*,c.name AS customer_name,c.country FROM quotes q JOIN customers c ON c.id=q.customer_id WHERE 1=1"
        args=(cid,) if cid else ()
        where=" AND q.customer_id=" if cid else ""
        return [dict(r) for r in self._query(
            source+(where+"?" if cid else "")+" ORDER BY q.created_at DESC,q.id DESC LIMIT 300",
            source+(where+"%s" if cid else "")+" ORDER BY q.created_at DESC NULLS LAST,q.id COLLATE \"C\" DESC LIMIT 300",args)]

    def products(self,limit):
        rows=self._query("SELECT * FROM products ORDER BY category,code LIMIT ?",
                         "SELECT * FROM products ORDER BY category COLLATE \"C\" NULLS FIRST,code COLLATE \"C\" LIMIT %s",(limit,))
        data=[dict(r) for r in rows]
        # Original ORDER BY category resolves to output alias (COALESCE).
        categories=[dict(r) for r in self._query(
            "SELECT COALESCE(category,'未分类') category,count(*) n FROM products GROUP BY category ORDER BY category",
            """SELECT COALESCE(category,'未分类') category,count(*) n FROM products GROUP BY category
               ORDER BY COALESCE(category,'未分类') COLLATE "C" """)]
        return data,categories

    def opportunity(self,cid,oid):
        return self._query("SELECT 1 FROM sales_opportunities WHERE id=? AND customer_id=? LIMIT 1",
                           "SELECT 1 FROM sales_opportunities WHERE id=%s AND customer_id=%s LIMIT 1",(oid,cid)).fetchone() is not None

    def next_id(self,table):
        prefix=PREFIXES[table]
        if self.dialect=="sqlite":return IdGen(self.conn,table,prefix).next()
        # Database function owns a stable counter row; no shared MAX+1 race.
        from postgres_display_ids import next_display_id
        return next_display_id(self.conn,table)

    def insert(self,table,values):
        if not values or not set(values)<=FIELDS[table]:raise ValueError("Unapproved insert fields")
        fields=",".join(values);params=",".join(self.marker for _ in values)
        return self.conn.execute(f"INSERT INTO {table}({fields}) VALUES({params})",tuple(values.values()))

    def audit(self,entity,eid,field,old,new,*,reason,actor):
        AUDIT.log_change(self.conn,entity,eid,field,old,new,reason=reason,actor=actor,
                         write_row=(lambda v:self.insert("change_log",v)) if self.dialect=="postgresql" else None)

    def task_for_update(self,tid,*,lock=True):
        columns="customer_id,status,assigned_user_id,due_date,note,is_send,worker_state"
        return self._query("SELECT "+columns+" FROM tasks WHERE id=?",
                           "SELECT "+columns+" FROM tasks WHERE id=%s"+(" FOR UPDATE" if lock else ""),(tid,)).fetchone()

    def complete_task(self,tid,stamp1,stamp2):
        return self._query("UPDATE tasks SET status='done',done_at=?,updated_at=? WHERE id=? AND status='open'",
                           "UPDATE tasks SET status='done',done_at=%s,updated_at=%s WHERE id=%s AND status='open'",(stamp1,stamp2,tid)).rowcount

    def reschedule_task(self,tid,changes,stamp):
        if not changes or not set(changes)<={"due_date","note"}:raise ValueError("Unapproved task fields")
        return self.conn.execute("UPDATE tasks SET "+",".join(k+"="+self.marker for k in changes)+
            ",updated_at="+self.marker+" WHERE id="+self.marker,(*changes.values(),stamp,tid)).rowcount

    def customer_edit_fields(self,cid):
        query="SELECT notes,country,region,status,stop_reason,stop_note FROM customers WHERE id="
        return dict(self._query(query+"?",query+"%s",(cid,)).fetchone())

    def edit_customer(self,cid,uid,changes,stamp):
        if not changes or not set(changes)<={"notes","country","region","stop_reason","stop_note"}:
            raise ValueError("Unapproved customer fields")
        return self.conn.execute("UPDATE customers SET "+",".join(k+"="+self.marker for k in changes)+
            ",updated_at="+self.marker+" WHERE id="+self.marker+" AND owner_user_id="+self.marker,
            (*changes.values(),stamp,cid,uid)).rowcount
