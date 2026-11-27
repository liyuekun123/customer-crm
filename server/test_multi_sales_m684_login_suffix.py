"""M6-84 login prefix and fixed domain UI, synthetic SQLite and passwords."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
import httpx
from fastapi.testclient import TestClient
import auth_gateway as GATE

class CompanyEmailSuffixLoginTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m684-login-")
        self.addCleanup(self.temp.cleanup)
        db=Path(self.temp.name)/"synthetic_users.db"
        self.db=db
        with sqlite3.connect(db) as conn:
            conn.execute("""CREATE TABLE crm_users(
                id TEXT PRIMARY KEY, username TEXT UNIQUE,
                display_name TEXT, role TEXT, status TEXT,
                session_version INTEGER NOT NULL DEFAULT 1
            )""")
            conn.executemany("INSERT INTO crm_users VALUES(?,?,?,?,?,1)", [
                ("usr_alex","alexli","Alex","admin","active"),
                ("usr_iris","iris@lanjingchemical.com","Iris","sales","active"),
                ("usr_other","person@example.test","Another","sales","active"),
                ("usr_paused","paused@lanjingchemical.com","Suspended","sales","suspended")
            ])
            conn.executescript("""
                CREATE TABLE channel_accounts(id,company_id,channel,address_normalized);
                CREATE TABLE user_channel_bindings(user_id,account_id,permission,active);
                INSERT INTO channel_accounts VALUES('mail_alex','LANJING','email','alex@lanjingchemical.com');
                INSERT INTO user_channel_bindings VALUES('usr_alex','mail_alex','owner',1);
            """)
        credentials={"alexli":"synthetic-admin-001",
                     "iris@lanjingchemical.com":"synthetic-iris-002",
                     "person@example.test":"synthetic-other-003",
                     "paused@lanjingchemical.com":"synthetic-paused-004"}
        self.resolved=[]
        def resolver(user):
            self.resolved.append(user)
            return credentials.get(user,"")
        app=GATE.create_app(username="alexli",password="unused",
            session_secret="synthetic-long-signing-secret-abcdefgh123456789",
            multi_user=True,users_db_path=str(db),
            user_password_resolver=resolver,
            upstream_transport=httpx.MockTransport(
                lambda req:httpx.Response(404,content=b"no upstream")))
        self.client=TestClient(app,base_url="https://crm.example.test",follow_redirects=False)
        self.addCleanup(self.client.close)

    def login(self,user,password):
        self.client.cookies.clear()
        return self.client.post("/_auth/login",data={
            "username":user,"password":password,"next":"/"
        },follow_redirects=False)

    def test_suffix_visual_is_fixed_not_part_of_editable_value(self):
        page=self.client.get("/_auth/login")
        self.assertEqual(page.status_code,200)
        self.assertIn('id="mail-suffix"',page.text)
        self.assertIn('@lanjingchemical.com</span>',page.text)
        self.assertIn('id="username" name="username" type="text" value=""',page.text)
        self.assertIn('placeholder="iris"',page.text)
        self.assertNotIn('name="username" type="text" value="@lanjingchemical.com"',page.text)

    def test_short_iris_login_resolves_full_keychain_username(self):
        result=self.login("iris","synthetic-iris-002")
        self.assertEqual(result.status_code,303)
        self.assertEqual(result.headers["location"],"/")
        self.assertIn("luoke_crm_session",self.client.cookies)
        self.assertEqual(self.resolved[-1],"iris@lanjingchemical.com")

    def test_full_email_paste_and_uppercase_email(self):
        for username in ("iris@lanjingchemical.com","IRIS@LANJINGCHEMICAL.COM"):
            result=self.login(username,"synthetic-iris-002")
            self.assertEqual(result.status_code,303,username)
            self.assertEqual(self.resolved[-1],"iris@lanjingchemical.com")

    def test_alexli_is_unchanged_without_appended_domain(self):
        result=self.login("alexli","synthetic-admin-001")
        self.assertEqual(result.status_code,303)
        self.assertEqual(self.resolved[-1],"alexli")

    def test_alex_aliases_use_original_password_and_same_session_identity(self):
        for name in ('alex', 'alex@lanjingchemical.com', 'ALEX@LANJINGCHEMICAL.COM', 'alexli'):
            self.assertEqual(self.login(name, 'synthetic-admin-001').status_code, 303, name)
            self.assertEqual(self.resolved[-1], 'alexli')
            token=self.client.cookies.get('luoke_crm_session')
            identity=GATE._read_multi_session(token,
                secret='synthetic-long-signing-secret-abcdefgh123456789')
            self.assertEqual(identity[:2], ('usr_alex', 1))
            self.assertEqual(self.login(name, 'synthetic-iris-002').status_code, 401, name)
            self.assertNotIn('luoke_crm_session', self.client.cookies)

    def test_alias_requires_unique_active_owner_binding(self):
        for sql in (
            "UPDATE user_channel_bindings SET active=0",
            "UPDATE user_channel_bindings SET permission='delegate'",
            "UPDATE crm_users SET status='suspended' WHERE id='usr_alex'",
            "UPDATE channel_accounts SET company_id='OTHER'",
            "INSERT INTO user_channel_bindings VALUES('usr_iris','mail_alex','owner',1)",
        ):
            with self.subTest(sql=sql):
                with sqlite3.connect(self.db) as conn:
                    conn.execute(sql)
                    conn.commit()
                self.assertEqual(self.login('alex@lanjingchemical.com', 'synthetic-admin-001').status_code, 401)
                with sqlite3.connect(self.db) as conn:
                    conn.execute("DELETE FROM user_channel_bindings")
                    conn.execute("INSERT INTO user_channel_bindings VALUES('usr_alex','mail_alex','owner',1)")
                    conn.execute("UPDATE crm_users SET status='active' WHERE id='usr_alex'")
                    conn.execute("UPDATE channel_accounts SET company_id='LANJING'")

    def test_invalid_name_password_and_suspended_employee(self):
        for user,password in (
            ("iris","incorrect"),
            ("other","synthetic-other-003"),
            ("unknown","any"),
            ("paused","synthetic-paused-004"),
            ("@lanjingchemical.com","synthetic-iris-002"),
        ):
            r=self.login(user,password)
            self.assertEqual(r.status_code,401,user)
            self.assertNotIn("luoke_crm_session",self.client.cookies)
        self.assertEqual(self.login("person@example.test","synthetic-other-003").status_code,303)

    def test_single_user_gateway_still_has_legacy_username_field(self):
        page=GATE._login_html("/",default_user="alexli",email_suffix_enabled=False)
        self.assertNotIn('id="mail-suffix"',page)
        self.assertIn('name="username" type="text" value="alexli"',page)
