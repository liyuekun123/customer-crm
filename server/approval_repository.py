"""Explicit approval ledger/transaction port. SQLite remains production.

PG requires a trusted internal service login and an existing transaction.
No arbitrary query translation or production endpoint.
"""
from contextlib import contextmanager
import database_access as DB
import account_limit_config as CONFIG


class SQLiteApprovalRepository:
    def __init__(self,conn):self.conn=conn
    def configured(self):return CONFIG.enabled(self.conn)
    def config(self):return CONFIG.read(self.conn)
    def limits(self,uid):return CONFIG.limits(self.conn,uid)
    def accounts(self):return CONFIG.accounts(self.conn)
    def active_owner(self,uid):return CONFIG.active_owner(self.conn,uid)
    def owner(self,cid):return CONFIG.owner_for_customer(self.conn,cid)
    def count(self,table,uid):return DB.pending_approval_count(self.conn,table,owner_user_id=uid)
    def groups(self,channel):return DB.pending_approval_groups(self.conn,channel)
    def lock(self):DB.reserve_approval_write(self.conn)
    def snapshot(self):return DB.read_snapshot(self.conn)


class PostgresApprovalRepository:
    def __init__(self,conn):
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(conn)
        self.conn=conn
        self._lock_xid=None
        role=conn.execute("SELECT session_user::text").fetchone()[0]
        if role in ("p3_task_context_reader","p3_qev_draft_reader","p3_procurement_admission","p3_intake_dependency"):
            if conn.execute("SHOW transaction_read_only").fetchone()[0]!="on":
                raise PermissionError("Task capacity projection is read-only")
        elif role not in ("p3_budget_worker","p3_budget_config","p3_qev_draft_claim","p3_qev_draft_swap"):
            raise PermissionError("Approval ledger requires internal rehearsal role")
        self._role=role
    def configured(self):
        return bool(self._record()[0])
    def _record(self):
        r=self.conn.execute("SELECT configured,payload FROM approval_runtime_config WHERE id=1").fetchone()
        if not r:raise RuntimeError("Missing approval config")
        return r
    def config(self):
        return CONFIG.normalize(self._record()[1])
    def limits(self,uid):return dict(self.config()["defaults"])
    def accounts(self):
        return [dict(r) for r in self.conn.execute('SELECT id,display_name,role,status FROM crm_users WHERE status=\'active\' ORDER BY role COLLATE "C",display_name COLLATE "C",id COLLATE "C"')]
    def active_owner(self,uid):
        return bool(uid and self.conn.execute("SELECT 1 FROM crm_users WHERE id=%s AND status='active'",(uid,)).fetchone())
    def owner(self,cid):
        row=self.conn.execute("SELECT owner_user_id FROM customers WHERE id=%s",(cid,)).fetchone()
        return row[0] if row else None
    def count(self,table,uid):
        self._require_snapshot()
        return DB.pending_approval_count(self.conn,table,owner_user_id=uid,dialect="postgresql")
    def groups(self,channel):
        self._require_snapshot()
        return DB.pending_approval_groups(self.conn,channel)
    def lock(self):
        if self._role in ("p3_task_context_reader","p3_qev_draft_reader","p3_procurement_admission","p3_intake_dependency"):
            raise PermissionError("Task capacity projection cannot reserve approval slots")
        if self.conn.execute("SHOW transaction_isolation").fetchone()[0]!="read committed":
            raise RuntimeError("Admission requires READ COMMITTED")
        self.conn.execute("SELECT lock_approval_runtime()")
        self._lock_xid=self.conn.execute("SELECT pg_current_xact_id_if_assigned()::text").fetchone()[0]
        if not self._lock_xid:raise RuntimeError("Approval lock has no transaction identity")
    def _require_snapshot(self):
        from postgres_rehearsal_adapter import require_transaction
        require_transaction(self.conn)
        # RC needs the common lock in THIS transaction, not a Python flag
        # left over from an earlier checkout/commit. RR gives one snapshot.
        iso,xid=self.conn.execute("SELECT current_setting('transaction_isolation'),pg_current_xact_id_if_assigned()::text").fetchone()
        if iso!="repeatable read" and (not self._lock_xid or xid!=self._lock_xid):
            raise RuntimeError("Approval snapshot requires repeatable read or shared write lock")
    @contextmanager
    def snapshot(self):
        self._require_snapshot()
        yield
    def update_config(self,actor,mode,values,*,stamp=None):
        if self.conn.execute("SELECT session_user::text").fetchone()[0]!="p3_budget_config":
            raise PermissionError("Configuration role required")
        modes=CONFIG.validate_modes({k:mode for k in CONFIG.KEYS} if isinstance(mode,str) else mode)
        values=CONFIG.validate(values)
        self.lock()
        record=CONFIG.apply_update(self.config(),actor,modes,values,stamp=stamp)
        from psycopg.types.json import Jsonb
        changed=self.conn.execute("UPDATE approval_runtime_config SET configured=true,payload=%s WHERE id=1",(Jsonb(record),)).rowcount
        if changed!=1:raise RuntimeError("Missing config")
        return record
