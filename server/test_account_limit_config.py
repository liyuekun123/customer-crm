"""Two mutually exclusive budget scopes and trusted admin API."""
import json, os, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from fastapi import HTTPException
import db
import account_limit_config as C
import approval_budget_service as B
import lanjing_procurement_contact_research_service as R
import router_email as ROUTER
import email_ai_provider as A

DEFAULTS={"email":25,"whatsapp":8,"procurement_daily":12,"prospect_daily":100}
DAY="2026-11-25"

class AccountLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="crm-owner-budget-")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"test.db"
        self.conn=db.get_conn(str(self.path))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        if "receipt_source" not in {r[1] for r in self.conn.execute("PRAGMA table_info(provider_call_audit)")}:
            self.conn.execute("ALTER TABLE provider_call_audit ADD COLUMN receipt_source TEXT")

        self.conn.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES('usr_budget_iris','budget_iris','Fixture Iris','sales','active')")
        for cid,owner,domain in (("CUS-A","usr_alex","example.com"),("CUS-I","usr_budget_iris","example.org"),("CUS-N",None,"example.net")):
            self.conn.execute("INSERT INTO customers(id,name,owner_user_id,domain,status,created_at,updated_at) VALUES(?,?,?,?,'待开发',?,?)",(cid,cid,owner,domain,DAY+" 08:00:00",DAY+" 08:00:00"))
        self.conn.commit()
        C.update(self.conn,"usr_alex","per_account",DEFAULTS)
    def add_email(self,idx,cid,owner,held=False):
        self.conn.execute("""INSERT INTO email_outbox(id,customer_id,to_addr,subject,body_text,status,approval_status,content_hash,created_at,updated_at,sales_owner_user_id,review_held_at)
           VALUES(?,?,?,'Subject','Body','awaiting_approval','awaiting_approval',?,?,?,?,?)""",(f"EML-{idx}",cid,f"test{idx}@example.test",f"h-{idx}",DAY,DAY,owner,DAY if held else None))
        self.conn.commit()
    def test_account_full_does_not_starve_other_owner(self):
        for i in range(25):self.add_email(i,"CUS-I","usr_budget_iris")
        self.add_email(30,"CUS-A","usr_alex",held=True)
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-N")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-A",owner_user_id="usr_budget_iris")["allowed"])
        self.assertEqual(B.snapshot(self.conn)["remaining"]["email"],25)
        self.assertEqual(B.snapshot(self.conn,owner_user_id="usr_alex")["counts"]["email"],0)
        self.conn.execute("UPDATE email_outbox SET review_held_at=? WHERE id='EML-1'",(DAY,))
        self.conn.commit()
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
    def test_personal_mode_no_company_cap_even_after_50_emails(self):
        import agent_work_sync as SYNC
        import agent_work_watchdog as WATCH
        import datetime as dt
        for i in range(25):
            self.add_email(i,"CUS-I","usr_budget_iris")
            self.add_email(i+25,"CUS-A","usr_alex")
        self.conn.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES('usr_third','budget_third','Third','sales','active')")
        self.conn.execute("INSERT INTO customers(id,name,owner_user_id,domain) VALUES('CUS-T','Third customer','usr_third','example.edu')")
        self.conn.commit()
        budget=B.snapshot(self.conn)
        self.assertEqual(budget["counts"]["email"],50)
        self.assertFalse(budget["company_cap_enabled"])
        self.assertEqual(budget["caps"],{"email":None,"whatsapp":None,"total":None})
        self.assertEqual(budget["aggregate_capacity"]["email"],75)
        self.assertEqual(budget["remaining"]["email"],25)
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-T")["allowed"])
        self.add_email(51,"CUS-T","usr_third")
        budget=B.snapshot(self.conn)
        self.assertEqual(budget["counts"]["email"],51)
        with patch.object(SYNC.AWS,"queue_snapshot",return_value={"counts":{"auto":3,"approval":51},"approval_budget":budget}),patch.object(SYNC.AWS,"process_batch",return_value={"summary":{"selected":3}}) as process,patch.object(SYNC,"_set"):
            out=SYNC._tick()
            self.assertEqual(out["action"],"processed")
            self.assertIsNone(out["approval_cap"])
            process.assert_called_once()
        state=WATCH.assess(worker_status={"enabled":True,"running":True,"interval_seconds":600,"last_tick":DAY+" 10:00:00","approval_cap":25,"approval_scope":"accounts_aggregate","approval_remaining":budget["remaining"]},counts={"auto":3,"approval":51},recent_runs=[],due_non_send=0,now=dt.datetime(2026,11,25,10,0,10),startup_age_seconds=3600)
        self.assertEqual(state["health"],"healthy")
        C.update(self.conn,"usr_alex","company",DEFAULTS)
        company=B.snapshot(self.conn)
        self.assertTrue(company["company_cap_enabled"])
        self.assertEqual(company["caps"]["email"],25)
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-T")["allowed"])
        # A full email channel must not suppress available WhatsApp work.
        self.assertEqual(company["remaining"]["total"],8)
        self.assertTrue(B.check(self.conn,"whatsapp",customer_id="CUS-T")["allowed"])
        C.update(self.conn,"usr_alex","company",{**DEFAULTS,"whatsapp":0})
        both_full=B.snapshot(self.conn)
        with patch.object(SYNC.AWS,"queue_snapshot",return_value={"counts":{"auto":3,"approval":51},"approval_budget":both_full}),patch.object(SYNC.AWS,"process_batch") as process,patch.object(SYNC,"_set"):
            out=SYNC._tick()
            self.assertEqual(out["action"],"paused_approval_cap")
            process.assert_not_called()

    def test_mixed_scopes_each_metric_independent(self):
        for i in range(25):self.add_email(i,"CUS-I","usr_budget_iris")
        modes={k:"per_account" for k in DEFAULTS}
        modes["whatsapp"]="company"
        modes["procurement_daily"]="company"
        C.update(self.conn,"usr_alex",modes,DEFAULTS)
        b=B.snapshot(self.conn)
        self.assertIsNone(b["caps"]["email"])
        self.assertEqual(b["caps"]["whatsapp"],8)
        self.assertEqual(b["remaining"]["whatsapp"],8)
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
        self.assertEqual(R._provider_research_budget(self.conn,DAY,owner_user_id="usr_alex")["scope"],"company")
        # Old combined cap is retired, regardless of its historical mode.
        legacy={"version":3,"modes":{**modes,"total":"company"},"defaults":{**DEFAULTS,"total":1},"history":[]}
        C.path(self.conn).write_text(json.dumps(legacy))
        b=B.snapshot(self.conn)
        self.assertIsNone(b["caps"]["total"])
        self.assertFalse(b["total_limit_enabled"])
        self.assertEqual(b["remaining"]["email"],25)
        self.assertEqual(b["remaining"]["whatsapp"],8)
        self.assertEqual(b["remaining"]["total"],33)
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertTrue(B.check(self.conn,"whatsapp",customer_id="CUS-I")["allowed"])
        # Combined count above the former limit cannot block a channel.
        for i in range(24):self.add_email(30+i,"CUS-A","usr_alex")
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertTrue(B.check(self.conn,"whatsapp",customer_id="CUS-I")["allowed"])
        self.assertEqual(C.read(self.conn)["modes"],modes)
        C.update(self.conn,"usr_alex",modes,DEFAULTS)
        self.assertNotIn("total",C.read(self.conn)["defaults"])
        self.assertNotIn("total",C.read(self.conn)["modes"])

    def test_company_email_personal_whatsapp_shared_not_multiplied(self):
        self.add_email(1,"CUS-I","usr_budget_iris")
        modes={k:"per_account" for k in DEFAULTS}
        modes["email"]="company"
        C.update(self.conn,"usr_alex",modes,{**DEFAULTS,"email":3})
        b=B.snapshot(self.conn)
        self.assertEqual(b["caps"]["email"],3)
        self.assertIsNone(b["caps"]["total"])
        self.assertEqual(b["remaining"]["email"],2)
        self.assertEqual(B.aggregate_remaining(b["accounts"],b["modes"],b["company_remaining"],{"email":1})["email"],1)
        self.add_email(2,"CUS-A","usr_alex")
        self.add_email(3,"CUS-A","usr_alex")
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
        self.assertTrue(B.check(self.conn,"whatsapp",customer_id="CUS-I")["allowed"])

    def test_company_shared_capacity_and_switch_back(self):
        for i in range(25):self.add_email(i,"CUS-I","usr_budget_iris")
        C.update(self.conn,"usr_alex","company",DEFAULTS)
        self.assertEqual(B.snapshot(self.conn)["scope"],"company")
        self.assertEqual(B.snapshot(self.conn)["caps"]["email"],25)
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertFalse(B.check(self.conn,"email",owner_user_id="usr_alex")["allowed"])
        self.assertTrue(B.check(self.conn,"whatsapp",customer_id="CUS-A")["allowed"])
        C.update(self.conn,"usr_alex","per_account",DEFAULTS)
        self.assertTrue(B.check(self.conn,"email",customer_id="CUS-A")["allowed"])
        self.assertFalse(B.check(self.conn,"email",customer_id="CUS-I")["allowed"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],25)

    def test_uniform_limits_zero_atomic_store_and_validation(self):
        C.update(self.conn,"usr_alex","per_account",{**DEFAULTS,"email":0})
        for cid in ("CUS-A","CUS-I"):
            self.assertFalse(B.check(self.conn,"email",customer_id=cid)["allowed"])
            self.assertTrue(B.check(self.conn,"whatsapp",customer_id=cid)["allowed"])
        C.update(self.conn,"usr_alex","company",{**DEFAULTS,"email":30})
        self.assertEqual(C.limits(self.conn,"usr_alex")["email"],30)
        self.assertEqual(C.limits(self.conn,"usr_budget_iris")["email"],30)
        self.assertEqual(C.path(self.conn).stat().st_mode & 0o777,0o600)
        self.assertGreaterEqual(len(C.read(self.conn)["history"]),2)
        for bad in (-1,True,1.5,10001):
            with self.assertRaises(ValueError):C.update(self.conn,"usr_alex","company",{**DEFAULTS,"email":bad})
        with self.assertRaises(ValueError):C.update(self.conn,"usr_alex","override",DEFAULTS)

    def test_legacy_config_defaults_to_personal_and_ignores_overrides(self):
        legacy={k:v for k,v in DEFAULTS.items() if k!="prospect_daily"}
        C.path(self.conn).write_text(json.dumps({"version":1,"defaults":legacy,"overrides":{"usr_alex":{**legacy,"email":99}},"history":[]}))
        self.assertTrue(C.per_account(self.conn,"email"))
        self.assertTrue(C.per_account(self.conn,"procurement_daily"))
        self.assertFalse(C.per_account(self.conn,"prospect_daily"))
        self.assertEqual(C.limits(self.conn,"usr_alex"),{**legacy,"prospect_daily":50})
        saved=C.update(self.conn,"usr_alex","company",DEFAULTS)
        self.assertNotIn("overrides",saved)
        self.assertEqual(saved["history"][-1]["retired_overrides"]["usr_alex"]["email"],99)

    def test_procurement_per_account_and_historical_attribution(self):
        def audit(idx,cid,recorded,status="completed",receipt="new_http_execution"):
            meta={"audit_id":"PCA-"+str(idx),"task_name":"discover_procurement_contacts_v1","prompt_version":"fixture","provider_mode":"http","model":"synthetic","skill_routing":{"procurement_budget_owner":recorded} if recorded else {},"refs":{"customer_id":cid},"started_at":DAY+" 09:00:00","finished_at":DAY+" 09:00:01","receipt_source":receipt}
            fields={r[1] for r in self.conn.execute("PRAGMA table_info(provider_call_audit)")}
            data={"id":meta["audit_id"],"task_name":meta["task_name"],"prompt_version":"fixture","provider_mode":"http","model":"synthetic","status":status,"customer_id":cid,"skill_routing_version":"test","skill_routing_json":json.dumps(meta["skill_routing"]),"skills_loaded_json":"[]","skill_manifests_json":"[]","jev_policy_json":"{}","started_at":meta["started_at"],"finished_at":meta["finished_at"],"created_at":meta["started_at"],"receipt_source":receipt}
            data={k:v for k,v in data.items() if k in fields}
            self.conn.execute("INSERT INTO provider_call_audit("+",".join(data)+") VALUES("+",".join("?" for _ in data)+")",tuple(data.values()))
        for i in range(12):audit(i,"CUS-I",None)
        audit(20,"CUS-A","usr_budget_iris",receipt="cached")
        audit(21,"CUS-I","usr_alex",status="result_uncertain")
        self.conn.commit()
        a=R._provider_research_budget(self.conn,DAY,owner_user_id="usr_alex")
        i=R._provider_research_budget(self.conn,DAY,owner_user_id="usr_budget_iris")
        self.assertEqual(a["new_or_uncertain_calls"],1);self.assertTrue(a["eligible"])
        self.assertEqual(i["new_or_uncertain_calls"],12);self.assertFalse(i["eligible"])
        self.assertEqual(i["proven_receipt_reuses"],1)
        self.assertEqual(i["legacy_current_owner_estimate"],12)
        C.update(self.conn,"usr_alex","company",DEFAULTS)
        usage=C.usage_snapshot(self.conn,day=DAY)
        self.assertEqual(usage["company_used"]["procurement_daily"],13)
        by_id={a["id"]:a for a in usage["accounts"]}
        self.assertEqual(by_id["usr_alex"]["used"]["procurement_daily"],1)
        self.assertEqual(by_id["usr_budget_iris"]["used"]["procurement_daily"],12)
        self.assertEqual(usage["other_used"]["procurement_daily"],0)
        for owner in ("usr_alex","usr_budget_iris"):
            shared=R._provider_research_budget(self.conn,DAY,owner_user_id=owner)
            self.assertEqual(shared["scope"],"company")
            self.assertEqual(shared["new_or_uncertain_calls"],13)
            self.assertFalse(shared["eligible"])
        C.update(self.conn,"usr_alex","company",{**DEFAULTS,"procurement_daily":14})
        self.assertTrue(R._provider_research_budget(self.conn,DAY,owner_user_id="usr_alex")["eligible"])
        C.update(self.conn,"usr_alex","per_account",DEFAULTS)
        self.assertEqual(R._provider_research_budget(self.conn,DAY,owner_user_id="usr_alex")["new_or_uncertain_calls"],1)
        self.assertFalse(R._provider_research_budget(self.conn,DAY,owner_user_id="usr_budget_iris")["eligible"])

        R.ensure_schema(self.conn)
        # Native owner-priority SQL must bind account list at the right location.
        selected=R._next_customer(self.conn,DAY+" 10:00:00")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["owner_user_id"],"usr_alex")
        token=C.PROCUREMENT_OWNER.set("usr_alex")
        try:
            meta=A._provider_audit_meta("discover_procurement_contacts_v1","fixture",{"customer_id":"CUS-A"},{},[],DAY)
            self.assertEqual(meta["skill_routing"]["procurement_budget_owner"],"usr_alex")
        finally:C.PROCUREMENT_OWNER.reset(token)
    def test_usage_counts_actual_pending_and_shared_modes(self):
        self.add_email(1,"CUS-A","usr_alex")
        self.add_email(2,"CUS-I","usr_budget_iris")
        self.add_email(3,"CUS-I","usr_budget_iris",held=True)
        self.add_email(4,"CUS-N",None)
        for mode in ("per_account","company"):
            C.update(self.conn,"usr_alex",mode,DEFAULTS)
            before=C.path(self.conn).read_bytes()
            out=C.usage_snapshot(self.conn,day=DAY)
            by_id={a["id"]:a for a in out["accounts"]}
            self.assertEqual(by_id["usr_alex"]["used"]["email"],1)
            self.assertEqual(by_id["usr_budget_iris"]["used"]["email"],1)
            self.assertEqual(out["company_used"]["email"],3)
            self.assertEqual(out["other_used"]["email"],1)
            self.assertEqual(out["limits"],DEFAULTS)
            self.assertEqual(out["modes"]["email"],mode)
            self.assertEqual(C.path(self.conn).read_bytes(),before)

    def test_admin_endpoint_read_write_and_employee_denial(self):
        admin=SimpleNamespace(state=SimpleNamespace(crm_native_signed_admin=True))
        employee=SimpleNamespace(state=SimpleNamespace(crm_native_signed_admin=False,crm_user_role="sales"))
        real=db.get_conn
        with patch.object(ROUTER,"get_conn",side_effect=lambda:real(str(self.path))):
            result=ROUTER.get_account_limits(admin)
            self.assertEqual(result["limits"],DEFAULTS)
            self.assertEqual(result["mode"],"per_account")
            usage=ROUTER.get_account_limits(admin,usage=True)
            self.assertEqual(usage["limits"],DEFAULTS)
            self.assertEqual(len(usage["accounts"]),2)
            with self.assertRaises(HTTPException):ROUTER.get_account_limits(employee,usage=True)
            out=ROUTER.save_account_limits(admin,{"modes":{k:"company" for k in DEFAULTS},"limits":{**DEFAULTS,"email":5}})
            self.assertTrue(out["ok"])
            self.assertEqual(C.limits(self.conn,"usr_budget_iris")["email"],5)
            self.assertEqual(out["mode"],"company")
            self.assertNotIn("accounts",out)
            with self.assertRaises(HTTPException):ROUTER.save_account_limits(admin,{"action":"override","owner_user_id":"usr_budget_iris","limits":DEFAULTS})
            with self.assertRaises(HTTPException):ROUTER.get_account_limits(employee)
            with self.assertRaises(HTTPException):ROUTER.save_account_limits(employee,{"modes":{k:"company" for k in DEFAULTS},"limits":DEFAULTS})
