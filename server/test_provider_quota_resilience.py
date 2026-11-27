"""Isolated regression: no real customer, network or Codex request."""
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import provider_efficiency_guard as G
import provider_result_receipt as R
import email_ai_provider as AIP


class QuotaResilience(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings=Path(self.tmp.name)/"settings.json"
        self.now=dt.datetime.now(G.SHANGHAI)
    def test_backoff_persisted_and_half_open(self):
        now=self.now
        for hours in (2,4,8,12,12):
            self.assertTrue(G.trip(self.settings,"quota exhausted",now=now))
            state=G.circuit_state(self.settings,now=now)
            self.assertEqual(dt.datetime.fromisoformat(state["probe_after"]),now+dt.timedelta(hours=hours))
            now+=dt.timedelta(hours=hours)
            self.assertEqual(G.circuit_state(self.settings,now=now)["phase"],"half_open")
    def test_probe_exclusion_and_success(self):
        G.trip(self.settings,"quota exhausted",now=self.now-dt.timedelta(hours=3))
        with G.admission(self.settings) as probe:
            self.assertEqual(probe["phase"],"half_open")
            with self.assertRaises(G.QuotaAdmissionPaused):
                with G.admission(self.settings):pass
            G.finish_probe(self.settings,probe,success=True)
        self.assertEqual(G.circuit_state(self.settings)["phase"],"available")
    def test_cache_does_not_clear_half_open(self):
        G.trip(self.settings,"quota exhausted",now=self.now-dt.timedelta(hours=3))
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"require_provider_enabled"),patch.object(AIP,"_codex_request_admitted",return_value={"_provider_audit":{"result_delivery_source":"cached"}}):
            AIP._codex_request("fake","v1",{})
        self.assertEqual(G.circuit_state(self.settings)["phase"],"half_open")
    def test_manual_pause_does_not_probe(self):
        G.trip(self.settings,"quota exhausted",now=self.now-dt.timedelta(hours=3))
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"require_provider_enabled",side_effect=AIP.ProviderPausedError("manual")),patch.object(AIP,"_codex_request_admitted") as call:
            with self.assertRaises(AIP.ProviderPausedError):AIP._codex_request("fake","v1",{})
            call.assert_not_called()
        self.assertEqual(G.circuit_state(self.settings)["phase"],"half_open")
    def test_corrupt_state_fails_closed(self):
        G.state_path(self.settings).write_text("broken")
        self.assertTrue(G.circuit_state(self.settings)["paused"])
    def test_neutral_outcome_never_changes_counts(self):
        conn=sqlite3.connect(":memory:");self.addCleanup(conn.close)
        conn.row_factory=sqlite3.Row
        G.mark(conn,"CUS-FAKE","hash","provider_error")
        old=dict(conn.execute("SELECT * FROM provider_copy_yield").fetchone())
        for result in G.NEUTRAL_OUTCOMES:
            G.mark(conn,"CUS-FAKE","hash",result)
        self.assertEqual(old,dict(conn.execute("SELECT * FROM provider_copy_yield").fetchone()))
        self.assertEqual(G.audit_outcome("failed","quota exhausted","new_codex_execution"),"quota_exhausted")
        self.assertEqual(G.audit_outcome("failed","duplicate","deduplicated_no_call"),"deduplicated_no_call")
        self.assertEqual(G.audit_outcome("failed","network","new_codex_execution"),"failed")
    def test_refused_receipt_rearms_only_after_allowed(self):
        root=Path(self.tmp.name)/"receipts"
        key="a"*64
        path,_,_=R.reserve(root,key,schema={"type":"object"},max_bytes=4096)
        R.quota_refused(path,"upstream_definitive_quota_refusal_no_output")
        with self.assertRaises(R.CircuitPausedNoCall):
            R.reserve(root,key,schema={"type":"object"},max_bytes=4096,allow_new=False)
        path,old,origin=R.reserve(root,key,schema={"type":"object"},max_bytes=4096)
        self.assertEqual((old,origin),(None,"new"))
        self.assertEqual(len(list(root.glob("quota-refused-*"))),1)
        R.uncertain(path,"unknown")
        with self.assertRaises(R.OutcomeUncertain):
            R.reserve(root,key,schema={"type":"object"},max_bytes=4096)
    def test_end_to_end_mock_refusal_then_resume(self):
        calls=[]
        def fake(args,**kwargs):
            calls.append(1)
            if len(calls)==1:return SimpleNamespace(returncode=1,stderr="quota exhausted")
            Path(args[args.index("-o")+1]).write_text(json.dumps({"decision":"uncertain","confidence":0.5,"business_role":"unknown","reason":"Synthetic fixture","evidence_refs":[]}))
            return SimpleNamespace(returncode=0,stderr="")
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"CODEX_CWD",self.tmp.name),patch.object(AIP,"MODE","codex"),patch.object(AIP,"resolve_codex_bin",return_value="/bin/echo"),patch.object(AIP,"require_provider_enabled"),patch.object(AIP,"_persist_provider_call_audit",return_value=True) as audit,patch.object(AIP.subprocess,"run",side_effect=fake):
            args=("classify_prospect_relevance_v1","fixture-v1",{"prospect":{"company_name":"Fake"}})
            with self.assertRaises(AIP.ProviderQuotaError):AIP._codex_request(*args)
            self.assertEqual(audit.call_args.kwargs["status"],"quota_exhausted")
            with self.assertRaises(AIP.ProviderQuotaError):AIP._codex_request(*args)
            self.assertEqual(len(calls),1)
            G._write_state(self.settings,{"until":(self.now-dt.timedelta(hours=1)).isoformat(),"probe_after":(self.now-dt.timedelta(minutes=6)).isoformat(),"observed_at":self.now.isoformat(),"backoff_level":0})
            result=AIP._codex_request(*args)
            self.assertEqual(result["decision"],"uncertain")
            self.assertEqual(G.circuit_state(self.settings)["phase"],"available")
            self.assertEqual(len(calls),2)

    def test_explicit_connectivity_can_verify_recovery_during_wait_or_half_open(self):
        for offset in (0,-3):
            G._write_state(self.settings,{"until":(self.now+dt.timedelta(hours=offset+2)).isoformat(),"probe_after":(self.now+dt.timedelta(hours=offset+2)).isoformat(),"observed_at":self.now.isoformat(),"backoff_level":0})
            def success(*a):
                with self.assertRaises(G.QuotaAdmissionPaused):
                    with G.admission(self.settings):pass
                with self.assertRaises(G.QuotaAdmissionPaused):
                    with G.manual_test_admission(self.settings):pass
                return {"ok":True,"kind":"ok","message":"MODEL_OK"}
            with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"require_provider_enabled"),patch.object(AIP,"_test_connectivity_admitted",side_effect=success) as call:
                result=AIP.test_connectivity("fake")
                self.assertTrue(result["ok"])
                self.assertTrue(result["recovery_probe"])
                self.assertTrue(result["quota"]["recovery_ramp"])
                self.assertEqual(result["quota"]["phase"],"available")
                call.assert_called_once()
    def test_manual_failure_never_shortens_wait_and_reports_actual_error(self):
        for offset in (0,-3):
            for message in ("quota exhausted","network failed"):
                until=self.now+dt.timedelta(hours=offset+2)
                G._write_state(self.settings,{"until":until.isoformat(),"probe_after":until.isoformat(),"observed_at":self.now.isoformat(),"backoff_level":0})
                with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"require_provider_enabled"),patch.object(AIP,"_test_connectivity_admitted",return_value={"ok":False,"kind":"network","message":message}) as call:
                    result=AIP.test_connectivity("fake")
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["message"],message)
                    self.assertTrue(result["quota"]["paused"])
                    self.assertGreaterEqual(dt.datetime.fromisoformat(result["quota"]["probe_after"]),until)
                    if message=="network failed":
                        self.assertEqual(result["quota"]["reason"],"codex_subscription_usage_limit" if offset==0 else "connectivity_probe_failed")
                    call.assert_called_once()
    def test_manual_test_during_ramp_and_corrupt_state(self):
        G.trip(self.settings,"quota exhausted",now=self.now-dt.timedelta(hours=3))
        G.finish_probe(self.settings,G.circuit_state(self.settings),success=True)
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"require_provider_enabled"),patch.object(AIP,"_test_connectivity_admitted",return_value={"ok":True,"kind":"ok","message":"MODEL_OK"}) as call:
            self.assertTrue(AIP.test_connectivity("fake")["ok"])
            self.assertTrue(G.circuit_state(self.settings)["recovery_ramp"])
            G.state_path(self.settings).write_text("corrupt")
            result=AIP.test_connectivity("fake")
            self.assertEqual(result["kind"],"test_not_executed")
            call.assert_called_once()

    def test_historical_normalization_keeps_source_records(self):
        conn=sqlite3.connect(":memory:");self.addCleanup(conn.close)
        conn.execute("CREATE TABLE provider_call_audit(id,task_name,status,started_at,error,receipt_source)")
        conn.executemany("INSERT INTO provider_call_audit VALUES(?,?,?,?,?,?)",[
            ("A","test","failed","2026-11-25","quota exhausted","new_codex_execution"),
            ("B","test","failed","2026-11-25","duplicate","deduplicated_no_call"),
            ("C","test","error","2026-11-25","network",""),
            ("D","test","completed","2026-11-25","","cached")])
        rows=G.audit_rows(conn,since="2026-11-25")
        counts=G.audit_counts(rows)
        self.assertEqual(counts["failed"],1)
        self.assertEqual(counts["quota_exhausted"],1)
        self.assertEqual(counts["deduplicated_no_call"],1)
        self.assertEqual(counts["cached_or_recovered"],1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM provider_call_audit WHERE status='failed'").fetchone()[0],2)

    def test_staged_recovery_order_and_persistence(self):
        G._write_state(self.settings,{"until":self.now.isoformat(),"probe_after":self.now.isoformat(),"observed_at":self.now.isoformat(),"backoff_level":0})
        tasks=("analyze_customer_reply_v1","generate_opportunity_whatsapp_v1","generate_customer_followup_v1","discover_procurement_contacts_v1","generate_initial_outreach_v1","classify_prospect_relevance_v1")
        for minute in range(6):
            state=G.circuit_state(self.settings,now=self.now+dt.timedelta(minutes=minute))
            self.assertEqual(state["phase"],"half_open")
            self.assertEqual([G.recovery_allows(state,t) for t in tasks],[rank<=minute for rank in range(6)])
        G.finish_probe(self.settings,G.circuit_state(self.settings,now=self.now),success=True,now=self.now)
        self.assertTrue(G.circuit_state(self.settings,now=self.now)["recovery_ramp"])
        self.assertFalse(G.circuit_state(self.settings,now=self.now+dt.timedelta(minutes=11))["recovery_ramp"])

    def test_local_wait_does_not_extend_half_open(self):
        G.trip(self.settings,"quota exhausted",now=self.now-dt.timedelta(hours=3))
        before=G.circuit_state(self.settings)
        with patch.object(AIP,"RUNTIME_SETTINGS_PATH",self.settings),patch.object(AIP,"require_provider_enabled"),patch.object(AIP,"_codex_request_admitted",side_effect=AIP.ProviderQuotaError("priority wait")):
            with self.assertRaises(AIP.ProviderQuotaError):AIP._codex_request("fake","v1",{})
        self.assertEqual(G.circuit_state(self.settings)["probe_after"],before["probe_after"])

    def test_cross_process_exclusion_during_probe_and_ramp(self):
        import subprocess,sys
        G.trip(self.settings,"quota exhausted",now=self.now-dt.timedelta(hours=3))
        child="import sys,provider_efficiency_guard as G; from pathlib import Path\ntry:\n with G.admission(Path(sys.argv[1])):sys.exit(3)\nexcept G.QuotaAdmissionPaused:sys.exit(0)"
        with G.admission(self.settings) as probe:
            self.assertEqual(subprocess.run([sys.executable,"-c",child,str(self.settings)],capture_output=True,timeout=10).returncode,0)
            G.finish_probe(self.settings,probe,success=True)
        with G.admission(self.settings):
            self.assertEqual(subprocess.run([sys.executable,"-c",child,str(self.settings)],capture_output=True,timeout=10).returncode,0)
