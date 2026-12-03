"""Archived Luoke deep-link API: exact lineage, read-only, no LAN PII bypass.

Mocks both business database and immutable archive; no real customer operations.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import router_lanjing as R


class ArchivedLuokeViewerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="test-luoke-deeplink-")
        self.addCleanup(self.dir.cleanup)
        db_path = Path(self.dir.name) / "account-links.db"
        with sqlite3.connect(db_path) as conn:
            conn.executescript("""
            CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT NOT NULL);
            CREATE TABLE lanjing_history_links(
                lanjing_customer_id TEXT PRIMARY KEY,legacy_customer_id TEXT NOT NULL);
            INSERT INTO customers(id,name) VALUES
                 ('CUS-9001','Fixture Historical Customer'),('CUS-9002','Unlinked Customer'),
                 ('CUS-9003','Verified Luoke Merge Primary');
            INSERT INTO lanjing_history_links(lanjing_customer_id,legacy_customer_id)
                 VALUES('CUS-9001','CUS-0123'),('CUS-9003','CUS-0049');
            """)
        def open_db():
            c=sqlite3.connect(db_path)
            c.row_factory=sqlite3.Row
            return c

        self.patches = [
            patch.object(R.LANJING, "_open", new=open_db),
            patch.object(R.LUOKE_ARCHIVE,"history_by_id",side_effect=self.archive),
            patch.object(R.LUOKE_ARCHIVE,"exact_archive_merge_target",side_effect=self.merge),
            patch.object(R.KNOWLEDGE,"history",side_effect=self.knowledge),
        ]
        for obj in self.patches:
            obj.start()
            self.addCleanup(obj.stop)
        self.good=TestClient(app.app,client=("127.0.0.1",5134))
        self.bad=TestClient(app.app,client=("192.168.31.49",5134))
        self.addCleanup(self.good.close)
        self.addCleanup(self.bad.close)

    @staticmethod
    def merge(legacy_id):
        return ({"legacy_customer_id":"CUS-0049","name":"Verified Luoke Merge Primary",
                 "has_profile":True,"not_lanjing_merge_authorization":True}
                if legacy_id=="CUS-0123" else None)

    @staticmethod
    def archive(legacy_id, *, events_limit):
        if legacy_id != "CUS-0123":
            raise AssertionError("archive must use exact stored legacy ID")
        return {
            "historical_source":"LUOKE","historical_database_readonly":True,
            "legacy_customer_id":legacy_id,
            "customer_identity":{
                "name":"Fixture Historical Customer",
                "last_verified_company_profile":"# 旧档案\\n" + "研究记录" * 2200,
                "legacy_notes":"已合并到另一个主体，需要核实"
            },
            "legacy_business_status_only":{"status":"暂停"},
            "contact_suppression":{
                "legacy_customer_excluded":True,
                "legacy_customer_exclusion_reason":"已合并到其他记录"
            },
            "recent_legacy_events":[], "contact_evidence":[],
            "legacy_actual_outbound_email_only":[],
            "legacy_inbound_customer_email":[], "legacy_quote_reference_only":[]
        }

    @staticmethod
    def knowledge(legacy_id, *, max_evidence):
        if legacy_id != "CUS-0123":
            raise AssertionError("knowledge must use exact stored legacy ID")
        return {
            "company":{"name":"Fixture Historical Customer"},
            "historical_only":{"status":"暂停","last_contact_at":"2025-01-01"},
            "historical_product_mentions":["AO-1010"],
            "contact_eligibility":"needs_review",
            "contacts":[],"evidence":[],
            "restrictions":[
                {"severity":"hard_block","channel":"email","reason":"historical bounce"},
                {"severity":"manual_review_hold","channel":"all","reason":"previous merge"}
            ]
        }

    def test_historical_context_preserves_complete_profile_and_channel_restrictions(self):
        r=self.good.get("/api/lanjing/accounts/CUS-9001/historical-context")
        self.assertEqual(r.status_code,200,r.text)
        p=r.json()
        self.assertTrue(p["has_legacy_history"])
        self.assertEqual(p["legacy_customer_id"],"CUS-0123")
        self.assertGreater(len(p["legacy_profile_md"]),4000)
        self.assertEqual(p["legacy_restriction_summary"]["email_hard_blocks"],1)
        self.assertEqual(p["legacy_restriction_summary"]["company_hard_blocks"],0)
        self.assertEqual(p["legacy_restriction_summary"]["review_holds"],1)
        self.assertEqual(p["legacy_view_path"],"/luoke-history.html?account=CUS-9001")
        self.assertEqual(p["legacy_exclude_reason_reference_only"],"已合并到其他记录")
        self.assertEqual(p["archive_merge_target"]["lanjing_customer_id"],"CUS-9003")
        self.assertTrue(p["archive_merge_target"]["not_lanjing_merge_authorization"])

    def test_deep_link_only_uses_confirmed_identity_mapping(self):
        r=self.good.get("/api/lanjing/accounts/CUS-9001/luoke-archive")
        self.assertEqual(r.status_code,200,r.text)
        p=r.json()
        self.assertTrue(p["read_only"])
        self.assertEqual(p["legacy_customer_id"],"CUS-0123")
        self.assertTrue(p["no_cross_company_send_authorization"])
        self.assertEqual(p["archive_merge_target"]["lanjing_customer_id"],"CUS-9003")
        self.assertGreater(len(p["customer_identity"]["last_verified_company_profile"]),4000)
        no_link=self.good.get("/api/lanjing/accounts/CUS-9002/luoke-archive")
        self.assertEqual(no_link.status_code,404)
        no_info=self.good.get("/api/lanjing/accounts/CUS-9002/historical-context")
        self.assertEqual(no_info.status_code,200)
        self.assertFalse(no_info.json()["has_legacy_history"])

    def test_inline_full_view_loads_exact_mapped_customer_not_lanjing_id(self):
        def full_archive(legacy_id):
            result=self.archive(legacy_id,events_limit=65)
            result['full_history']={'customer':{'name':'Fixture Historical Customer'},
                                    'contacts':[], 'events':[{'body':'Complete synthetic message'}],
                                    'tasks':[], 'quotes':[], 'email_outbox':[],
                                    'email_inbound':[], 'whatsapp_outbox':[],
                                    'whatsapp_inbound':[]}
            return result
        with patch.object(R.LUOKE_ARCHIVE,'full_history_by_id',side_effect=full_archive) as reader:
            response=self.good.get('/api/lanjing/accounts/CUS-9001/luoke-archive?full=true')
            self.assertEqual(response.status_code,200,response.text)
            reader.assert_called_once_with('CUS-0123')
            self.assertTrue(response.json()['read_only'])
            self.assertEqual(response.json()['full_history']['events'][0]['body'],
                             'Complete synthetic message')

    def test_direct_lan_cannot_read_historical_pii(self):
        for path in [
          "/api/lanjing/accounts/CUS-9001/historical-context",
          "/api/lanjing/accounts/CUS-9001/luoke-archive"
        ]:
            self.assertEqual(self.bad.get(path).status_code,403)

    def test_native_signed_employees_can_read_from_forwarded_public_ip(self):
        from fastapi import FastAPI
        import db
        import multi_sales_native_asgi_m640 as NATIVE
        import sales_auth_context as AUTH
        import os
        identity=Path(self.dir.name)/"identity.db"
        with sqlite3.connect(identity) as c:
            c.row_factory=sqlite3.Row
            db.init_db(c)
            c.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES('usr_archive_iris','archive.iris@lanjingchemical.com','Synthetic Iris','sales','active')")
            c.execute("""INSERT INTO channel_accounts(id,company_id,channel,address_normalized,verification_status,enabled)
                VALUES('mail_archive_iris','LANJING','email','archive.iris@lanjingchemical.com','verified',1)""")
            c.execute("""INSERT INTO user_channel_bindings(user_id,account_id,permission,is_default,active)
                VALUES('usr_archive_iris','mail_archive_iris','owner',1,1)""")
            c.commit()
        legacy=FastAPI()
        legacy.include_router(R.router)
        secret="synthetic-native-archive-secret-0123456789"
        with patch.dict(os.environ,{"CRM_NATIVE_EMPLOYEE_ROUTING":"1","CRM_ACTIVE_COMPANY":"LANJING","CRM_TEST_MODE":"1"}):
            native=NATIVE.NativeEmployeeGate(legacy,FastAPI(),identity_db=identity,signing_secret=secret)
            with TestClient(native,client=("203.0.113.42",5134)) as remote, TestClient(native,client=("127.0.0.1",5134)) as local:
                for path in ("/api/lanjing/accounts/CUS-9001/historical-context",
                             "/api/lanjing/accounts/CUS-9001/luoke-archive"):
                    self.assertEqual(remote.get(path).status_code,403)
                    self.assertEqual(local.get(path).status_code,403)
                    self.assertEqual(remote.get(path,headers={"crm_native_signed_admin":"true","x-forwarded-for":"127.0.0.1"}).status_code,403)
                    self.assertEqual(remote.get(path,headers=AUTH.make_headers("GET",path,b"","usr_alex",secret+"wrong")).status_code,401)
                    signed=AUTH.make_headers("GET",path,b"","usr_archive_iris",secret)
                    for key in AUTH.LEGACY_IDENTITY_HEADERS:
                        partial={k:v for k,v in signed.items() if k!=key}
                        self.assertEqual(remote.get(path,headers=partial).status_code,401)
                    # Protocol extensions cannot turn a legacy assertion
                    # into a PG approval assertion, or fall through unsigned.
                    for key,value in ((AUTH.HDR_NONCE,"0"*32),(AUTH.HDR_SESSION_VERSION,"1")):
                        self.assertEqual(remote.get(path,headers={key:value}).status_code,401)
                        self.assertEqual(remote.get(path,headers={**signed,key:value}).status_code,401)
                    pg=AUTH.make_nonce_headers("GET",path,b"","usr_archive_iris",secret,session_version=1)
                    self.assertEqual(remote.get(path,headers=pg).status_code,401)
                    for uid in ("usr_alex","usr_archive_iris"):
                        good=remote.get(path,headers=AUTH.make_headers("GET",path,b"",uid,secret))
                        self.assertEqual(good.status_code,200,good.text)
                        self.assertEqual(good.json()["legacy_customer_id"],"CUS-0123")
                    self.assertEqual(remote.post(path,headers=AUTH.make_headers("POST",path,b"","usr_archive_iris",secret)).status_code,404)
                path="/api/lanjing/accounts/CUS-9001/luoke-archive?full=true"
                with patch.object(R.LUOKE_ARCHIVE,"full_history_by_id",return_value={
                    **self.archive("CUS-0123",events_limit=65),
                    "full_history":{"customer":{"name":"Synthetic"},"events":[{"body":"Original text"}]}
                }):
                    for uid in ("usr_alex","usr_archive_iris"):
                        good=remote.get(path,headers=AUTH.make_headers("GET",path,b"",uid,secret))
                        self.assertEqual(good.status_code,200,good.text)
                        self.assertTrue(good.json()["read_only"])
                        self.assertEqual(good.json()["full_history"]["events"][0]["body"],"Original text")
                unrelated="/api/shared-knowledge/status"
                self.assertEqual(remote.get(unrelated,headers=AUTH.make_headers("GET",unrelated,b"","usr_archive_iris",secret)).status_code,404)

    def test_archive_viewer_is_static_and_readonly(self):
        r=self.good.get("/luoke-history.html?account=CUS-9001")
        self.assertEqual(r.status_code,200,r.text[:200])
        self.assertIn("永久封存",r.text)
        self.assertNotIn('method: "POST"',r.text)


if __name__=="__main__":
    unittest.main()
