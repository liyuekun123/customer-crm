"""Built-in native Neon management, isolated synthetic settings and responses."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import antigravity_agent_transport as T
import email_ai_provider as A
import provider_profiles as P


class NativeProfileTests(unittest.TestCase):
    def setUp(self):
        td=tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.settings=Path(td.name)/"settings.json"
        for key,value in (("RUNTIME_SETTINGS_PATH",self.settings),("MODE","codex"),
                          ("MODEL","gpt-test"),("resolve_antigravity_bin",lambda:"/fixture/agy")):
            m=patch.object(A,key,value);m.start();self.addCleanup(m.stop)

    @patch.object(P,"native_activation_ready",return_value=False)
    def test_native_profile_no_api_key_and_no_activation_before_acceptance(self,_gate):
        status=A.profile_status()
        native=[p for p in status["profiles"] if p["id"]==P.NEON_ID]
        self.assertEqual(len(native),1)
        self.assertEqual(native[0]["kind"],"antigravity")
        self.assertEqual(native[0]["model"],P.NEON_MODEL)
        self.assertTrue(native[0]["configured"])
        self.assertFalse(native[0]["activation_ready"])
        self.assertFalse(native[0]["has_api_key"])
        self.assertNotIn("api_key",native[0])
        self.assertNotIn("base_url",native[0])
        self.assertEqual(status["active_id"],"codex")
        with self.assertRaises(ValueError):P.set_manual(self.settings,P.NEON_ID,True)
        with self.assertRaises(ValueError):P.configure_priority(self.settings,[P.NEON_ID],True)
        with self.assertRaises(ValueError):P.delete(self.settings,P.NEON_ID)
        with patch.object(A,"_compatible_request") as http:
            with self.assertRaises(A.EmailAIError):
                A._invoke_profile(P.NEON_PROFILE,"classify_prospect_relevance_v1","v",{})
            http.assert_not_called()

    def test_test_saved_native_never_routes_to_http_or_switches(self):
        P.set_manual(self.settings,"codex")
        before=P.path(self.settings).read_bytes()
        fake=T.AgentResult({"answer":"MODEL_OK"},"fixture",
            {"input_tokens":10,"output_tokens":2,"thinking_tokens":1,"cache_read_tokens":0,"total_tokens":12},
            1.0,P.NEON_MODEL)
        with patch.object(T,"run_assignment",return_value=fake) as run,patch.object(A,"_compatible_chat") as http:
            response=A.test_saved_profile_connectivity(P.NEON_ID)
            self.assertTrue(response["ok"])
            self.assertEqual(response["activation_ready"],P.native_activation_ready())
            self.assertEqual(response["usage"]["total_tokens"],12)
            self.assertEqual(run.call_args.kwargs["model"],P.NEON_MODEL)
            self.assertEqual(run.call_args.kwargs["executable"],"/fixture/agy")
            self.assertIn("Synthetic connectivity",run.call_args.args[1])
            run.assert_called_once();http.assert_not_called()
            self.assertEqual(P.path(self.settings).read_bytes(),before)

    def test_released_profile_requires_explicit_manual_selection(self):
        self.assertTrue(P.native_activation_ready())
        status=A.profile_status()
        native=next(p for p in status["profiles"] if p["id"]==P.NEON_ID)
        self.assertTrue(native["activation_ready"])
        self.assertTrue(native["configured"])
        self.assertEqual(status["active_id"],"codex")
        with self.assertRaises(ValueError):P.set_manual(self.settings,P.NEON_ID,False)
        self.assertEqual(A.profile_status()["active_id"],"codex")
        P.set_manual(self.settings,P.NEON_ID,True)
        self.assertEqual(A.current_mode(),"antigravity")
        self.assertFalse(A.profile_status()["automatic_failover"])
        P.set_manual(self.settings,"codex")
        self.assertEqual(A.profile_status()["active_id"],"codex")

    def test_missing_cli_and_global_pause(self):
        with patch.object(A,"resolve_antigravity_bin",return_value=None),patch.object(T,"run_assignment") as run:
            self.assertFalse(next(p for p in A.profile_status()["profiles"] if p["id"]==P.NEON_ID)["configured"])
            self.assertFalse(A.test_saved_profile_connectivity(P.NEON_ID)["ok"])
            run.assert_not_called()
        A.save_provider_enabled(False)
        with patch.object(T,"run_assignment") as run:
            with self.assertRaises(A.ProviderPausedError):A.test_saved_profile_connectivity(P.NEON_ID)
            run.assert_not_called()

    def test_native_test_failure_is_not_a_success_or_http_fallback(self):
        with patch.object(T,"run_assignment",side_effect=T.AgentError("agent_timeout",started=True)) as run,patch.object(A,"_compatible_chat") as http:
            out=A.test_saved_profile_connectivity(P.NEON_ID)
            self.assertFalse(out["ok"])
            self.assertEqual(out["message"],"agent_timeout")
            run.assert_called_once();http.assert_not_called()

    def test_unsaved_api_probe_cannot_use_native_id(self):
        with patch.object(A,"_compatible_chat") as http:
            out=A.test_profile_connectivity({"id":P.NEON_ID,"api_key":"synthetic"})
            self.assertFalse(out["ok"])
            http.assert_not_called()

    def test_neon_model_for_task_effort_routing(self):
        self.assertEqual(P.neon_model_for_task("classify_inbound_inquiry_v1"),"gemini-4-neon-low")
        self.assertEqual(P.neon_model_for_task("extract_bounce_replacement_contacts_v1"),"gemini-4-neon-low")
        self.assertEqual(
            P.neon_model_for_task("generate_customer_followup_v1",prompt_version=A.FOLLOWUP_REVIEW_PROMPT_VERSION),
            "gemini-4-neon-low",
        )
        self.assertEqual(P.neon_model_for_task("classify_prospect_relevance_v1"),"gemini-4-neon-medium")
        self.assertEqual(P.neon_model_for_task("generate_customer_followup_v1"),"gemini-4-neon-medium")
        self.assertEqual(P.neon_model_for_task("generate_linkedin_outreach_v1"),"gemini-4-neon-medium")
        self.assertEqual(P.neon_model_for_task("generate_initial_outreach_v1"),"gemini-4-neon-high")
        self.assertEqual(P.neon_model_for_task("research_prospect_business_v2"),"gemini-4-neon-high")
        self.assertEqual(P.neon_model_for_task("discover_procurement_contacts_v1"),"gemini-4-neon-high")
        self.assertEqual(P.neon_model_for_task("analyze_customer_reply_v1"),"gemini-4-neon-high")
