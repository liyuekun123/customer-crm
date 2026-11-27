"""Cross-process proof: no write reservation during the credential probe."""
import subprocess
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
import sys
import unittest
from unittest.mock import patch
import router_staff_admin_m679 as STAFF


class ResumeTransactionTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"staff.db"
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript("""
            CREATE TABLE crm_users(id TEXT PRIMARY KEY,username TEXT,role TEXT,status TEXT,session_version INTEGER);
            CREATE TABLE user_channel_bindings(user_id TEXT,account_id TEXT,active INTEGER);
            CREATE TABLE channel_accounts(id TEXT PRIMARY KEY,company_id TEXT,channel TEXT,verification_status TEXT,enabled INTEGER);
            CREATE TABLE mailbox_transport_profiles(mailbox_account_id TEXT,status TEXT,transport_key TEXT);
            CREATE TABLE crm_sales_onboarding_audit(id TEXT,actor_user_id TEXT,subject_user_id TEXT,mailbox_account_id TEXT,event_type TEXT,details_json TEXT);
            INSERT INTO crm_users VALUES('usr_alex','alexli','admin','active',1);
            INSERT INTO crm_users VALUES('usr_new','new.employee@example.test','sales','suspended',2);
            INSERT INTO channel_accounts VALUES('mail_new','LANJING','email','verified',0);
            INSERT INTO user_channel_bindings VALUES('usr_new','mail_new',0);
            INSERT INTO mailbox_transport_profiles VALUES('mail_new','ready','http://127.0.0.1:4193');
            """)
        for p in (patch.object(STAFF,"_database",return_value=self.db),
                  patch.object(STAFF,"_admin",return_value={"id":"usr_alex","session_version":1}),
                  patch.object(STAFF,"_consume")):
            p.start(); self.addCleanup(p.stop)
        app=FastAPI()
        app.include_router(STAFF.router)
        self.client=TestClient(app,base_url="http://127.0.0.1:4180")
        self.addCleanup(self.client.close)

    def _resume(self,callback):
        with patch.object(STAFF.ONBOARD,"keychain_password_present",side_effect=callback):
            return self.client.post("/api/admin/staff/resume",
                headers={"Origin":"http://127.0.0.1:4180"},
                json={"user_id":"usr_new","confirmation":"RESUME new.employee@example.test"})

    def _other_process(self,mutate):
        script="""import sqlite3,sys,time
c=sqlite3.connect(sys.argv[1],timeout=0.2)
try:
    t=time.monotonic()
    c.execute("BEGIN IMMEDIATE")
    print("lock_wait_ms",round((time.monotonic()-t)*1000,2),flush=True)
    if sys.argv[2]=="1":
        c.execute("UPDATE crm_users SET session_version=session_version+1 WHERE id='usr_new'")
    c.commit()
finally:
    c.close()
"""
        result=subprocess.run([sys.executable,"-c",script,str(self.db),str(int(mutate))],
                              capture_output=True,text=True,timeout=5)
        self.assertEqual(result.returncode,0,result.stderr)
        print(result.stdout.strip(),flush=True)

    def test_external_probe_does_not_hold_writer_lock(self):
        def probe(*a,**kw):
            self._other_process(False)
            return False
        response=self._resume(probe)
        self.assertEqual(response.status_code,409,response.text)
        self.assertIn("credential",response.text.lower())

    def test_state_change_during_probe_is_not_overwritten(self):
        def probe(*a,**kw):
            self._other_process(True)
            return True
        response=self._resume(probe)
        self.assertEqual(response.status_code,409,response.text)
        self.assertIn("state changed",response.text.lower())
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT status FROM crm_users WHERE id='usr_new'").fetchone()[0],"suspended")

    def test_success_preserves_disabled_mailbox(self):
        response=self._resume(lambda *a,**kw:True)
        self.assertEqual(response.status_code,200,response.text)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT status,session_version FROM crm_users WHERE id='usr_new'").fetchone(),("active",3))
            self.assertEqual(c.execute("SELECT enabled FROM channel_accounts WHERE id='mail_new'").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT active FROM user_channel_bindings WHERE user_id='usr_new'").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT count(*) FROM crm_sales_onboarding_audit").fetchone()[0],1)
