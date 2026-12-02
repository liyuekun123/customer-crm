import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import email_ai_provider as A
import provider_profiles as P
import provider_efficiency_guard as G

class PriorityFailover(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.settings=Path(self.tmp.name)/"settings.json"
        for k,v in (("RUNTIME_SETTINGS_PATH",self.settings),("MODE","codex"),("MODEL","gpt-test")):
            p=patch.object(A,k,v);p.start();self.addCleanup(p.stop)
        p=patch.object(A,"resolve_codex_bin",return_value="/bin/echo");p.start();self.addCleanup(p.stop)
        self.ext=P.save(self.settings,{"id":P.PRESET_ID,"name":"External","model":"synthetic","base_url":"https://example.com/v1","api_key":"synthetic-key"})
        P.configure_priority(self.settings,["codex",self.ext],True)
        self.task="classify_prospect_relevance_v1"
    def test_priority_order_and_recovery(self):
        self.assertEqual(A.profile_status()["active_id"],"codex")
        G.trip(self.settings,"quota exhausted")
        self.assertEqual(A.profile_status()["active_id"],self.ext)
        self.assertIsNone(A.quota_wait_state(self.task))
        self.assertEqual(A.current_mode(),"http")
        G.trip(P.quota_settings(self.settings,P.find(P.read(self.settings),self.ext)),"quota exhausted")
        self.assertIsNone(A.profile_status()["active_id"])
        self.assertTrue(A.quota_wait_state(self.task)["paused"])
        self.assertFalse(A.provider_status()["callable"])
        now=dt.datetime.now(G.SHANGHAI)
        G._write_state(self.settings,{"until":(now-dt.timedelta(hours=1)).isoformat(),"probe_after":(now-dt.timedelta(minutes=10)).isoformat(),"observed_at":now.isoformat()})
        self.assertEqual(A.profile_status()["active_id"],"codex")
    def test_definitive_quota_falls_through_once_and_result_reused(self):
        def refused(*args):
            G.trip(self.settings,"quota exhausted")
            raise A.ProviderQuotaError("quota exhausted",outcome="quota_exhausted",fallback_safe=True)
        with patch.object(A,"_native_codex_request",side_effect=refused) as first,patch.object(A,"_compatible_request",return_value={"decision":"uncertain","_provider_audit":{"model":"synthetic","result_delivery_source":"new_http_execution"}}) as second:
            out=A._codex_request(self.task,"test-v1",{"company":"fake"})
            self.assertEqual(out["_provider_audit"]["model"],"synthetic")
            replay=A._codex_request(self.task,"test-v1",{"company":"fake"})
            self.assertEqual(replay["_provider_audit"]["result_delivery_source"],"cached")
            first.assert_called_once();second.assert_called_once()
    def test_unknown_output_never_runs_second_model_or_retries(self):
        with patch.object(A,"_native_codex_request",side_effect=A.EmailAIError("result uncertain")) as first,patch.object(A,"_compatible_request") as second:
            with self.assertRaises(A.EmailAIError):A._codex_request(self.task,"test-v1",{"company":"fake"})
            G.trip(self.settings,"quota exhausted")
            with self.assertRaises(A.EmailAIError):A._codex_request(self.task,"test-v1",{"company":"fake"})
            first.assert_called_once();second.assert_not_called()
    def test_ambiguous_quota_no_cross_model_retry(self):
        with patch.object(A,"_native_codex_request",side_effect=A.ProviderQuotaError("quota with partial output",outcome="quota_exhausted")) as first,patch.object(A,"_compatible_request") as second:
            with self.assertRaises(A.ProviderQuotaError):A._codex_request(self.task,"test-v1",{"company":"fake"})
            first.assert_called_once();second.assert_not_called()
    def test_external_opt_in_and_edit_delete_guard(self):
        extra=P.save(self.settings,{"name":"new","model":"new","base_url":"https://example.com/v1","api_key":"synthetic"})
        with self.assertRaises(ValueError):P.configure_priority(self.settings,[extra,"codex"])
        self.assertNotIn(extra,P.read(self.settings)["priority_order"])
        with self.assertRaises(ValueError):P.delete(self.settings,self.ext)
        P.configure_priority(self.settings,[self.ext,"codex"])
        self.assertEqual(A.profile_status()["active_id"],self.ext)
        P.configure_priority(self.settings,["codex"])
        P.delete(self.settings,self.ext)
    def test_global_pause_stops_all(self):
        A.save_provider_enabled(False)
        with patch.object(A,"_native_codex_request") as first,patch.object(A,"_compatible_request") as second:
            with self.assertRaises(A.ProviderPausedError):A._codex_request(self.task,"test-v1",{})
            first.assert_not_called();second.assert_not_called()

    def test_task_split_routes_and_wait_independently(self):
        P.configure_task_routes(self.settings,{"simple":[self.ext],"reasoning":["codex"]},True)
        simple="classify_inbound_inquiry_v1"
        self.assertEqual(A.active_profile(simple)["id"],self.ext)
        self.assertIsNone(A.active_profile(self.task))
        self.assertIsNone(A.active_profile("future_business_task_v1"))
        with patch.object(A,"_native_codex_request",return_value={"result":"native"}) as native,patch.object(A,"_compatible_request",return_value={"result":"external"}) as external:
            self.assertEqual(A._codex_request(simple,"split-v1",{"company":"fake"})["result"],"external")
            self.assertEqual(A._codex_request(self.task,"split-v1",{"company":"fake"})["result"],"native")
            G.trip(self.settings,"quota exhausted")
            self.assertIsNone(A.quota_wait_state(simple))
            self.assertTrue(A.quota_wait_state(self.task)["paused"])
            self.assertIsNone(A.quota_wait_state())
            with self.assertRaises(A.ProviderQuotaError):A._codex_request(self.task,"split-v1",{"company":"fake2"})
            native.assert_called_once();external.assert_called_once()
            self.assertTrue(A.profile_status()["task_route_status"]["simple"]["available"])
            self.assertFalse(A.profile_status()["task_route_status"]["reasoning"]["available"])

    def test_split_never_reuses_disallowed_cached_result_or_replays(self):
        P.configure_priority(self.settings,[self.ext,"codex"])
        with patch.object(A,"_compatible_request",return_value={"result":"old","_provider_audit":{"provider_mode":"http","provider_profile_id":self.ext}}) as external,patch.object(A,"_native_codex_request") as native:
            A._codex_request(self.task,"split-v2",{"company":"fake"})
            P.configure_task_routes(self.settings,{"simple":[self.ext],"reasoning":["codex"]},True)
            with self.assertRaises(A.ProviderResultUncertain):A._codex_request(self.task,"split-v2",{"company":"fake"})
            external.assert_called_once();native.assert_not_called()

    def test_split_pin_cannot_override_policy(self):
        P.configure_task_routes(self.settings,{"simple":[self.ext],"reasoning":["codex"]},True)
        pin=A._PINNED_PROFILE.set(P.find(P.read(self.settings),self.ext))
        try:
            with patch.object(A,"_compatible_request") as external,patch.object(A,"_native_codex_request") as native:
                with self.assertRaises(A.ProviderQuotaError):A._codex_request(self.task,"split-v3",{"company":"fake"})
                external.assert_not_called();native.assert_not_called()
        finally:A._PINNED_PROFILE.reset(pin)

    def test_split_validation_and_config_guard(self):
        routes={"simple":[self.ext],"reasoning":["codex"]}
        with self.assertRaises(ValueError):P.configure_task_routes(self.settings,routes)
        P.configure_task_routes(self.settings,routes,True)
        P.configure_priority(self.settings,["codex"])
        with self.assertRaises(ValueError):P.delete(self.settings,self.ext)
        with self.assertRaises(ValueError):P.configure_task_routes(self.settings,{"simple":[self.ext],"reasoning":[]},True)
        self.assertEqual(P.read(self.settings)["task_routes"],routes)
        P.configure_task_routes(self.settings,None)
        P.delete(self.settings,self.ext)

    def test_split_explicit_fallback_only_on_definitive_refusal(self):
        P.configure_task_routes(self.settings,{"simple":[self.ext,"codex"],"reasoning":["codex"]},True)
        def refused(*args):
            raise A.ProviderQuotaError("quota exhausted",fallback_safe=True)
        with patch.object(A,"_compatible_request",side_effect=refused) as external,patch.object(A,"_native_codex_request",return_value={"result":"native"}) as native:
            self.assertEqual(A._codex_request("classify_inbound_inquiry_v1","split-v4",{"company":"fake"})["result"],"native")
            external.assert_called_once();native.assert_called_once()

    def test_terminal_quota_proof_requires_no_inference_or_tool_progress(self):
        import json
        import provider_research_policy as R
        path=Path(self.tmp.name)/"events.jsonl"
        failed={"type":"turn.failed","error":{"message":"You've hit your usage limit"}}
        def write(events):
            path.write_text("\n".join(json.dumps(e) for e in events))
        write([{"type":"thread.started"},failed])
        self.assertTrue(R.quota_rejected_before_progress(path))
        for event in ({"type":"item.started","item":{"type":"web_search"}},
                      {"type":"item.completed","item":{"type":"reasoning"}},
                      {"type":"unexpected"}):
            write([{"type":"thread.started"},event,failed])
            self.assertFalse(R.quota_rejected_before_progress(path))
    def test_three_priority_models_and_all_refused_rearm(self):
        third=P.save(self.settings,{"name":"Third","model":"third","base_url":"https://example.org/v1","api_key":"synthetic"})
        P.configure_priority(self.settings,["codex",self.ext,third],True)
        def refuse_native(*args):
            G.trip(self.settings,"quota exhausted")
            raise A.ProviderQuotaError("quota exhausted",outcome="quota_exhausted",fallback_safe=True)
        called=[]
        def external(task,version,context,profile):
            called.append(profile["id"])
            if profile["id"]==self.ext:
                G.trip(P.quota_settings(self.settings,profile),"quota exhausted")
                raise A.ProviderQuotaError("quota exhausted",outcome="quota_exhausted",fallback_safe=True)
            return {"result":"third"}
        with patch.object(A,"_native_codex_request",side_effect=refuse_native),patch.object(A,"_compatible_request",side_effect=external):
            result=A._codex_request(self.task,"test-v1",{"company":"fake"})
        self.assertEqual(result["result"],"third")
        self.assertEqual(called,[self.ext,third])
        self.assertEqual(A.profile_status()["active_id"],third)
    def test_admin_priority_api_authorization(self):
        import router_email as ROUTER
        with patch.object(ROUTER,"_provider_profile_admin",side_effect=PermissionError),patch.object(P,"configure_priority") as save:
            with self.assertRaises(PermissionError):ROUTER.update_email_ai_profiles(object(),{"action":"set_priority","order":["codex"]})
            save.assert_not_called()

    def test_manual_selection_retires_automatic_routes_for_all_tasks(self):
        routes={"simple":[self.ext],"reasoning":["codex",self.ext]}
        P.configure_task_routes(self.settings,routes,True)
        before=P.read(self.settings)
        P.set_manual(self.settings,"codex")
        saved=P.read(self.settings)
        self.assertEqual(saved["manual_id"],"codex")
        self.assertNotIn("task_routes",saved)
        self.assertNotIn("priority_order",saved)
        self.assertEqual(saved["retired_auto_routes"]["task_routes"],before["task_routes"])
        for task in (self.task,"classify_inbound_inquiry_v1"):
            self.assertEqual([p for p,_ in P.ordered(self.settings,task_name=task)],["codex"])
            self.assertIsNone(A.active_profile(task))
        self.assertFalse(A.profile_status()["automatic_failover"])
        G.trip(self.settings,"quota exhausted")
        with patch.object(A,"_native_codex_request") as native,patch.object(A,"_compatible_request") as other:
            with self.assertRaises(A.ProviderQuotaError):
                A._codex_request(self.task,"manual-v1",{"company":"synthetic"})
            native.assert_not_called();other.assert_not_called()
        P.set_manual(self.settings,self.ext,True)
        self.assertEqual(A.active_profile(self.task)["id"],self.ext)
        self.assertEqual(A.active_profile("classify_inbound_inquiry_v1")["id"],self.ext)
        self.assertEqual(P.routed_ids(P.read(self.settings)),{self.ext})
        with self.assertRaises(ValueError):P.configure_priority(self.settings,["codex"])
        with self.assertRaises(ValueError):P.configure_task_routes(self.settings,routes,True)
        self.assertFalse(A.profile_status()["automatic_failover"])

    def test_manual_selection_never_reenables_pause_or_replays_old_receipt(self):
        P.set_manual(self.settings,"codex")
        with patch.object(A,"_native_codex_request",return_value={"result":"native"}) as native,patch.object(A,"_compatible_request") as external:
            self.assertEqual(A._codex_request(self.task,"manual-v2",{"company":"fake"})["result"],"native")
            P.set_manual(self.settings,self.ext,True)
            with self.assertRaises(A.ProviderResultUncertain):
                A._codex_request(self.task,"manual-v2",{"company":"fake"})
            native.assert_called_once();external.assert_not_called()
            A.save_provider_enabled(False)
            P.set_manual(self.settings,"codex")
            self.assertFalse(A.provider_enabled())
            with self.assertRaises(A.ProviderPausedError):
                A._codex_request(self.task,"manual-v3",{})
            native.assert_called_once()

    def test_manual_api_rejects_automatic_operations(self):
        import router_email as ROUTER
        from fastapi import HTTPException
        with patch.object(ROUTER,"_provider_profile_admin",return_value="usr_alex"):
            for action in ("restore_auto","set_priority","set_task_routes"):
                with self.assertRaises(HTTPException) as err:
                    ROUTER.update_email_ai_profiles(object(),{"action":action})
                self.assertEqual(err.exception.status_code,400)
