"""Private PostgreSQL gateway identity repository. No SQLite fallback."""
from postgres_runtime_pool import RuntimePool,endpoint
from contextlib import contextmanager
from psycopg import Error
from psycopg_pool import PoolTimeout


class IdentityUnavailable(RuntimeError):
    pass


class IdentityRepository:
    def __init__(self,pool):
        if not isinstance(pool,RuntimePool) or pool.role!="p3_identity_reader":
            raise ValueError("Dedicated private identity reader required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool

    @contextmanager
    def _read(self):
        try:
            with self.pool.transaction(read_only=True) as c:
                yield c
        except (Error,PoolTimeout) as exc:
            raise IdentityUnavailable("Private identity store unavailable") from exc

    def lookup(self,*,user_id=None,username=None):
        if bool(user_id)==bool(username):
            raise ValueError("Exactly one user identifier required")
        column="id" if user_id else "username"
        with self._read() as c:
            row=c.execute("SELECT id,username,display_name,role,status,session_version "
                          "FROM crm_users WHERE "+column+"=%s",(user_id or username,)).fetchone()
            return dict(row) if row else None

    def alex_alias(self,login):
        if login.strip().casefold() not in {"alex","alex@lanjingchemical.com"}:
            return None
        with self._read() as c:
            rows=c.execute("""SELECT DISTINCT b.user_id FROM user_channel_bindings b
                JOIN channel_accounts a ON a.id=b.account_id
                WHERE lower(a.address_normalized)='alex@lanjingchemical.com'
                  AND a.company_id='LANJING' AND a.channel='email'
                  AND b.active=1 AND b.permission='owner'""").fetchall()
            if len(rows)!=1:return None
            person=c.execute("""SELECT id,username,display_name,role,status,session_version
                FROM crm_users WHERE id=%s AND username='alexli'
                  AND role='admin' AND status='active'""",(rows[0][0],)).fetchone()
            return dict(person) if person else None
