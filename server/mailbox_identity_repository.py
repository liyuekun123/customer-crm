"""Explicit identity reads shared by SQLite and isolated PostgreSQL.
Never resolves credentials or authorizes transport.
"""
from database_access import Statement

ACCOUNT=Statement(
 """SELECT c.*, b.permission, b.active binding_active, u.status user_status,
 p.transport_key endpoint, p.status transport_status
 FROM channel_accounts c
 JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=:uid
 JOIN crm_users u ON u.id=b.user_id
 LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
 WHERE c.id=COALESCE(:account,(SELECT default_email_account_id FROM crm_user_preferences WHERE user_id=:uid))
 AND c.company_id='LANJING' AND c.channel='email'""",
 """SELECT c.*, b.permission, b.active binding_active, u.status user_status,
 p.transport_key endpoint, p.status transport_status
 FROM channel_accounts c
 JOIN user_channel_bindings b ON b.account_id=c.id AND b.user_id=%(uid)s
 JOIN crm_users u ON u.id=b.user_id
 LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
 WHERE c.id=COALESCE(CAST(%(account)s AS text),(SELECT default_email_account_id FROM crm_user_preferences WHERE user_id=%(uid)s))
 AND c.company_id='LANJING' AND c.channel='email'""",("uid","account"))
USER=Statement("SELECT username,role,status FROM crm_users WHERE id=:uid",
 "SELECT username,role,status FROM crm_users WHERE id=%(uid)s",("uid",))
SIGNATURE=Statement("SELECT * FROM email_account_signatures WHERE account_id=:account",
 "SELECT * FROM email_account_signatures WHERE account_id=%(account)s",("account",))
CUSTOMER=Statement("SELECT owner_user_id FROM customers WHERE id=:cid",
 "SELECT owner_user_id FROM customers WHERE id=%(cid)s",("cid",))
ACCOUNTS=Statement("""SELECT a.id FROM channel_accounts a JOIN user_channel_bindings b ON b.account_id=a.id
 JOIN crm_users u ON u.id=b.user_id WHERE b.user_id=:uid AND u.status='active' AND b.active=1
 AND a.company_id='LANJING' AND a.channel=:channel AND b.permission IN ('owner','delegate') ORDER BY a.id""",
 """SELECT a.id FROM channel_accounts a JOIN user_channel_bindings b ON b.account_id=a.id
 JOIN crm_users u ON u.id=b.user_id WHERE b.user_id=%(uid)s AND u.status='active' AND b.active=1
 AND a.company_id='LANJING' AND a.channel=%(channel)s AND b.permission IN ('owner','delegate') ORDER BY a.id COLLATE "C" """,
 ("uid","channel"))

class IdentityRepository:
    def __init__(self,conn,*,dialect=None):
        from database_access import db_dialect
        dialect=dialect or db_dialect(conn)
        self.conn=conn;self.dialect=dialect
        self.full_registry=bool(dialect=="sqlite" or getattr(conn,"_is_pg_compat",False))
        if dialect=="postgresql":
            if not hasattr(conn,"begin_write"):
                from postgres_rehearsal_adapter import require_transaction
                require_transaction(conn)
        elif dialect!="sqlite":raise ValueError("Unsupported dialect")
    def execute(self,statement,**values):
        sql,args=statement.bind(values,dialect=self.dialect)
        return self.conn.execute(sql,args)
    def account(self,uid,account):return self.execute(ACCOUNT,uid=uid,account=account).fetchone()
    def user(self,uid):return self.execute(USER,uid=uid).fetchone()
    def signature(self,account):return self.execute(SIGNATURE,account=account).fetchone()
    def owner(self,cid):return self.execute(CUSTOMER,cid=cid).fetchone()
    def hub_owner(self,uid,account):return self.execute(HUB_OWNER,uid=uid,account=account).fetchall()
    def owner_count(self,account):return self.execute(OWNER_COUNT,account=account).fetchone()[0]
    def display(self,uid):return self.execute(DISPLAY,uid=uid).fetchone()
    def active_names(self):return self.execute(ACTIVE_NAMES).fetchall()

    def account_ids(self,uid,channel="email"):
        return tuple(r[0] for r in self.execute(ACCOUNTS,uid=uid,channel=channel)) if uid else ()

HUB_OWNER=Statement("""SELECT u.id owner_user_id,u.username,u.role,u.status user_status,
 c.id account_id,c.address_normalized email,c.enabled,c.verification_status,b.active binding_active,b.permission,
 p.status transport_status,p.transport_key FROM channel_accounts c
 JOIN user_channel_bindings b ON b.account_id=c.id JOIN crm_users u ON u.id=b.user_id
 LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
 WHERE c.id=:account AND b.user_id=:uid AND c.company_id='LANJING' AND c.channel='email'""",
 """SELECT u.id owner_user_id,u.username,u.role,u.status user_status,
 c.id account_id,c.address_normalized email,c.enabled,c.verification_status,b.active binding_active,b.permission,
 p.status transport_status,p.transport_key FROM channel_accounts c
 JOIN user_channel_bindings b ON b.account_id=c.id JOIN crm_users u ON u.id=b.user_id
 LEFT JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
 WHERE c.id=%(account)s AND b.user_id=%(uid)s AND c.company_id='LANJING' AND c.channel='email'""",("uid","account"))
OWNER_COUNT=Statement("SELECT count(*) FROM user_channel_bindings b JOIN crm_users u ON u.id=b.user_id WHERE b.account_id=:account AND b.permission='owner'",
 "SELECT count(*) FROM user_channel_bindings b JOIN crm_users u ON u.id=b.user_id WHERE b.account_id=%(account)s AND b.permission='owner'",("account",))
DISPLAY=Statement("SELECT display_name FROM crm_users WHERE id=:uid","SELECT display_name FROM crm_users WHERE id=%(uid)s",("uid",))
ACTIVE_NAMES=Statement("SELECT display_name FROM crm_users WHERE status='active'","SELECT display_name FROM crm_users WHERE status='active'",())
