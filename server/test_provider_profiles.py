"""Isolated, no network, no actual credentials or customer data."""
import json, os, tempfile, unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from types import SimpleNamespace
from fastapi import HTTPException
import provider_profiles as P
import email_ai_provider as A
import router_email as ROUTER

TASK="classify_prospect_relevance_v1"
RESULT={"decision":"uncertain","confidence":0.5,"business_role":"unknown","reason":"fixture","evidence_refs":[]}

class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.settings=Path(self.tmp.name)/"settings.json"
        for name,value in (("RUNTIME_SETTINGS_PATH",self.settings),("MODE","codex"),("MODEL","gpt-test")):
            patcher=patch.object(A,name,value);patcher.start();self.addCleanup(patcher.stop)
        self.fields={"id":P.PRESET_ID,"name":"Agnes","model":"agnes-2.5-flash","base_url":"https://apihub.agnes-ai.com/v1","api_key":"synthetic-secret"}
    def save(self):
        return P.save(self.settings,self.fields)
    def activate(self):
        P.activate(self.settings,self.save(),True)
    def test_default_and_save_without_activation_or_key_echo(self):
        self.assertEqual(A.profile_status()["active_id"],"codex")
        self.assertFalse(A.profile_status()["profiles"][1]["configured"])
        self.save()
        data=A.profile_status()
        self.assertEqual(data["active_id"],"codex")
        self.assertTrue(data["profiles"][1]["has_api_key"])
        self.assertNotIn("synthetic-secret",json.dumps(data))
        self.assertEqual(os.stat(P.path(self.settings)).st_mode & 0o777,0o600)
        P.save(self.settings,{**self.fields,"api_key":""})
        self.assertEqual(P.find(P.read(self.settings),P.PRESET_ID)["api_key"],"synthetic-secret")
    def test_no_silent_key_forward_or_switch(self):
        self.save()
        with self.assertRaises(ValueError):P.save(self.settings,{**self.fields,"base_url":"https://other.example/v1","api_key":""})
        with self.assertRaises(ValueError):P.activate(self.settings,P.PRESET_ID)
        P.activate(self.settings,P.PRESET_ID,True)
        with self.assertRaises(ValueError):P.save(self.settings,self.fields)
        with self.assertRaises(ValueError):P.delete(self.settings,P.PRESET_ID)
        self.assertEqual(A.current_mode(),"http")
        P.activate(self.settings,"codex")
        self.assertEqual(A.current_mode(),"codex")
    def test_url_security(self):
        for url in ("http://public.example/v1","https://localhost/v1","https://127.0.0.1/v1","https://name:password@public.example/v1","https://public.example/v1?token=x","https://public.example/v1/chat/completions","https://192.168.1.1/v1"):
            with self.subTest(url=url),self.assertRaises(ValueError):P.validate_url(url)
        with patch.object(P.socket,"getaddrinfo",return_value=[(None,None,None,None,("127.0.0.1",443))]):
            with self.assertRaises(ValueError):P.check_public_host("https://public.example/v1")
    def test_switch_keeps_codex_quota_and_manual_pause(self):
        A.EFFICIENCY.trip(self.settings,"quota exhausted")
        self.assertTrue(A.quota_wait_state())
        self.activate()
        self.assertIsNone(A.quota_wait_state())
        self.assertEqual(A.provider_status()["effective_model"],"agnes-2.5-flash")
        self.assertEqual(A.provider_status()["research_capabilities"],[])
        A.save_provider_enabled(False)
        with self.assertRaises(A.ProviderPausedError):A.classify_prospect({})
        P.activate(self.settings,"codex")
        self.assertTrue(A.quota_wait_state())
        self.assertFalse(A.provider_enabled())
    def test_real_route_shape_receipt_cache_and_audit(self):
        self.activate()
        with patch.object(A,"_compatible_chat",return_value=json.dumps(RESULT)) as chat,patch.object(A,"_persist_provider_call_audit",return_value=True) as audit:
            first=A.classify_prospect({"prospect":{"company_name":"Synthetic"}})
            self.assertEqual(first["_provider_audit"]["model"],"agnes-2.5-flash")
            self.assertEqual(first["_provider_audit"]["provider_mode"],"http")
            self.assertEqual(first["_provider_audit"]["result_delivery_source"],"new_http_execution")
            self.assertEqual(audit.call_args.args[0]["provider_mode"],"http")
            second=A.classify_prospect({"prospect":{"company_name":"Synthetic"}})
            self.assertEqual(second["_provider_audit"]["result_delivery_source"],"cached")
            self.assertEqual(chat.call_count,1)
            self.assertIn("Schema:",chat.call_args.args[1][0]["content"])
    def test_external_quota_is_independent_and_no_second_call(self):
        self.activate()
        with patch.object(A,"_compatible_chat",side_effect=A.CompatibleQuotaRefusal("quota exhausted")) as chat,patch.object(A,"_persist_provider_call_audit",return_value=True) as audit:
            with self.assertRaises(A.ProviderQuotaError):A.classify_prospect({})
            self.assertEqual(audit.call_args.kwargs["status"],"quota_exhausted")
            with self.assertRaises(A.ProviderQuotaError):A.classify_prospect({})
            self.assertEqual(chat.call_count,1)
        P.activate(self.settings,"codex")
        self.assertIsNone(A.quota_wait_state())
    def test_bad_response_is_held_no_retry(self):
        self.activate()
        with patch.object(A,"_compatible_chat",return_value="not JSON") as chat,patch.object(A,"_persist_provider_call_audit",return_value=True):
            for i in range(2):
                with self.assertRaises(A.EmailAIError):A.classify_prospect({})
            self.assertEqual(chat.call_count,1)
    def test_connectivity_only_synthetic_and_does_not_switch(self):
        self.save()
        with patch.object(A,"_compatible_chat",return_value="MODEL_OK") as chat:
            result=A.test_profile_connectivity({**self.fields,"api_key":""})
            self.assertTrue(result["ok"])
            self.assertEqual(chat.call_args.args[1],[{"role":"user","content":"Reply with exactly: MODEL_OK"}])
            self.assertEqual(A.profile_status()["active_id"],"codex")
    def test_transport_openai_format_no_redirect_and_safe_error(self):
        self.save()
        profile=P.find(P.read(self.settings),P.PRESET_ID)
        response=MagicMock();response.__enter__.return_value=response
        response.read.return_value=json.dumps({"choices":[{"finish_reason":"stop","message":{"content":"MODEL_OK"}}]}).encode()
        with patch.object(P,"check_public_host",return_value=["104.18.19.62"]),patch.object(A.urllib.request,"build_opener") as op:
            op.return_value.open.return_value=response
            self.assertEqual(A._compatible_chat(profile,[{"role":"user","content":"MODEL_OK"}]),"MODEL_OK")
            req=op.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url,profile["base_url"]+"/chat/completions")
            self.assertEqual(req.get_header("Authorization"),"Bearer synthetic-secret")
            self.assertEqual(json.loads(req.data)["model"],profile["model"])
            self.assertIsInstance(op.call_args.args[1],A._NoRedirect)
    def test_admin_guard_for_native_and_unverified(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0"}):
            req=SimpleNamespace(state=SimpleNamespace(crm_native_signed_admin=True))
            self.assertEqual(ROUTER._provider_profile_admin(req),"usr_alex")
            for state in (SimpleNamespace(),SimpleNamespace(crm_native_signed_admin=False,crm_user_role="sales")):
                with self.assertRaises(HTTPException):ROUTER.get_email_ai_profiles(SimpleNamespace(state=state))

    def test_saved_active_model_test_uses_stored_key_without_switch_or_write(self):
        self.activate()
        before=P.path(self.settings).read_bytes()
        req=SimpleNamespace(state=SimpleNamespace(crm_native_signed_admin=True))
        with patch.object(A,"_compatible_chat",return_value="MODEL_OK") as chat:
            result=ROUTER.update_email_ai_profiles(req,{"action":"test_saved","id":P.PRESET_ID,
                "base_url":"https://wrong.example/v1","api_key":"wrong-key","model":"wrong-model"})
            self.assertTrue(result["ok"])
            profile,messages=chat.call_args.args
            self.assertEqual(profile["api_key"],"synthetic-secret")
            self.assertEqual(profile["base_url"],self.fields["base_url"])
            self.assertEqual(profile["model"],self.fields["model"])
            self.assertEqual(messages,[{"role":"user","content":"Reply with exactly: MODEL_OK"}])
            self.assertNotIn("synthetic-secret",json.dumps(result))
        self.assertEqual(P.path(self.settings).read_bytes(),before)
        self.assertEqual(A.profile_status()["active_id"],P.PRESET_ID)

    def test_saved_model_test_independent_of_active_and_quota_wait(self):
        self.activate()
        A.EFFICIENCY.trip(self.settings,"quota exhausted")
        external=P.quota_settings(self.settings,P.active(self.settings))
        A.EFFICIENCY.trip(external,"quota exhausted")
        with patch.object(A,"_compatible_chat",return_value="MODEL_OK") as chat,patch.object(A,"_test_connectivity_admitted",return_value={"ok":True,"kind":"ok","message":"MODEL_OK"}) as native:
            before=P.path(self.settings).read_bytes()
            self.assertTrue(A.test_saved_profile_connectivity("codex")["ok"])
            self.assertTrue(A.EFFICIENCY.circuit_state(external)["paused"])
            self.assertTrue(A.test_saved_profile_connectivity(P.PRESET_ID)["ok"])
            self.assertEqual(A.EFFICIENCY.circuit_state(external)["phase"],"available")
            self.assertEqual(A.profile_status()["active_id"],P.PRESET_ID)
            self.assertEqual(P.path(self.settings).read_bytes(),before)
            native.assert_called_once();chat.assert_called_once()
            A.save_provider_enabled(False)
            with self.assertRaises(A.ProviderPausedError):A.test_saved_profile_connectivity(P.PRESET_ID)
    def test_unsaved_changed_model_cannot_recover_saved_scope(self):
        self.save()
        stored=P.find(P.read(self.settings),P.PRESET_ID)
        scope=P.quota_settings(self.settings,stored)
        A.EFFICIENCY.trip(scope,"quota exhausted")
        with patch.object(A,"_compatible_chat",return_value="MODEL_OK"):
            self.assertTrue(A.test_profile_connectivity({**self.fields,"model":"another-model"})["ok"])
        self.assertTrue(A.EFFICIENCY.circuit_state(scope)["paused"])
        self.assertEqual(A.profile_status()["active_id"],"codex")

    def test_model_list_has_saved_profile_test_button(self):
        js=(Path(__file__).resolve().parents[1]/"web/app.js").read_text()
        self.assertIn('data-profile-test="${i}"',js)
        self.assertIn('action:"test_saved",id:p.id',js)

    def test_fake_ip_resolves_to_public_ip_and_pins_socket(self):
        with patch.object(P.socket,"getaddrinfo",return_value=[(None,None,None,None,("198.18.1.182",443))]),patch.object(P,"_public_dns_answers",return_value=["104.18.19.62"]) as dns:
            ips=P.check_public_host(self.fields["base_url"])
            self.assertEqual(ips,["104.18.19.62"])
            dns.assert_called_once_with("apihub.agnes-ai.com")
        connection=P.PinnedHTTPSConnection("apihub.agnes-ai.com",verified_host="apihub.agnes-ai.com",ip=ips[0],timeout=5)
        with patch.object(P.socket,"create_connection") as socket_open:
            connection._connect_verified(("apihub.agnes-ai.com",443),5)
            socket_open.assert_called_once_with(("104.18.19.62",443),5,None)
        self.assertEqual(connection.host,"apihub.agnes-ai.com")
        self.assertTrue(connection._context.check_hostname)

    def test_private_dns_never_falls_back_and_fake_private_answer_rejected(self):
        for answers in (["192.168.1.1"],["198.18.1.182","127.0.0.1"],["104.18.19.62","10.0.0.1"],["224.0.0.1"]):
            with patch.object(P.socket,"getaddrinfo",return_value=[(None,None,None,None,(x,443)) for x in answers]),patch.object(P,"_public_dns_answers") as dns:
                with self.assertRaises(ValueError):P.check_public_host(self.fields["base_url"])
                dns.assert_not_called()
        with patch.object(P.socket,"getaddrinfo",return_value=[(None,None,None,None,("198.18.1.182",443))]),patch.object(P,"_public_dns_answers",return_value=["127.0.0.1"]):
            with self.assertRaises(ValueError):P.check_public_host(self.fields["base_url"])
        with self.assertRaises(ValueError):P.PinnedHTTPSConnection("other.example",verified_host="apihub.agnes-ai.com",ip="104.18.19.62")
        with self.assertRaises(ValueError):P.PinnedHTTPSConnection("apihub.agnes-ai.com",verified_host="apihub.agnes-ai.com",ip="198.18.1.182")

    def test_preflight_no_call_receipt_can_recover(self):
        self.activate()
        with patch.object(A,"_compatible_chat",side_effect=[A.CompatiblePreflightError("DNS preflight failed"),json.dumps(RESULT)]) as chat,patch.object(A,"_persist_provider_call_audit",return_value=True) as audit:
            with self.assertRaises(A.CompatiblePreflightError):A.classify_prospect({})
            self.assertEqual(audit.call_args.kwargs["status"],"deduplicated_no_call")
            self.assertEqual(A.classify_prospect({})["decision"],"uncertain")
            self.assertEqual(chat.call_count,2)
