import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from antigravity_agent_transport import AgentError, MODELS, TASKS, parse_completed, run_assignment, structured_failure, verify_init

SCHEMA = {"type":"object","properties":{"answer":{"type":"string"}},
          "required":["answer"],"additionalProperties":False}
MODEL = "gemini-4-neon-high"
TASK = "generate_initial_outreach_v1"


def envelope(**overrides):
    result = {"status":"SUCCESS","conversation_id":"fixture-session","num_turns":1,
              "structured_output":{"answer":"fixture"},"response":'{"answer":"fixture"}',
              "json_schema":SCHEMA,"duration_seconds":1.2,
              "usage":{"input_tokens":100,"output_tokens":10,"thinking_tokens":5,
                       "cache_read_tokens":2,"total_tokens":110}}
    result.update(overrides)
    init = {"event":"init","conversation_id":"fixture-session","init":
            {"model":MODEL,"permission_mode":"request-review"}}
    step = {"event":"step_update","step_update":{"conversation_id":"fixture-session",
            "step_type":"user_input","step_index":0,"state":"DONE"}}
    return "\n".join(map(json.dumps,(init,step,{"event":"result","result":result})))


class TransportTests(unittest.TestCase):
    def test_structured_failure_does_not_trust_model_text_or_timeout(self):
        line='AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","message":"fixture"}'
        self.assertEqual(structured_failure(line,3),"agent_upstream_resource_exhausted")
        for text,code in ((line,0),(line,1),(line+"\n"+line,3),
                          ("quota exhausted",3),('AGY_ERROR: {"status":"DEADLINE_EXCEEDED"}',3),
                          ('AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","status":"OK"}',3)):
            self.assertIsNone(structured_failure(text,code))

    def test_success(self):
        result = parse_completed(envelope(), 0, SCHEMA, MODEL)
        self.assertEqual(result.result, {"answer":"fixture"})
        self.assertEqual(result.usage["total_tokens"], 110)
        local=parse_completed(envelope(structured_output=None,json_schema=None),0,SCHEMA,MODEL)
        self.assertEqual(local.result,result.result)

    def test_presentation_only_json_fence_is_accepted(self):
        fenced="\x60\x60\x60json\n{\"answer\":\"fixture\"}\n\x60\x60\x60"
        result=parse_completed(envelope(response=fenced,structured_output=None,json_schema=None),0,SCHEMA,MODEL)
        self.assertEqual(result.result,{"answer":"fixture"})
        for response in ("extra prose\n"+fenced,fenced+"\n"+fenced,
                         fenced.replace('"fixture"','42')):
            with self.assertRaises(AgentError):
                parse_completed(envelope(response=response,structured_output=None,json_schema=None),0,SCHEMA,MODEL)

    def test_fail_closed(self):
        for value in ("", "not json", envelope(status="RUNNING"), envelope(status="ERROR"),
                      envelope(num_turns=2), envelope(structured_output=None,response='{"answer":"fixture"}{"answer":"fixture"}'),
                      envelope(structured_output=None,response='{"answer":42}'),
                      envelope(json_schema={}), envelope(response='{"answer":"other"}'),
                      envelope(structured_output={"answer":42}), envelope(usage={}),
                      envelope(duration_seconds=-1), envelope(conversation_id=""),
                      envelope()+"\n"+envelope(), envelope()+'\n{"event":"step_update"}',
                      '{"event":"result","event":"result"}'):
            with self.subTest(value=value[:80]), self.assertRaises(AgentError) as ctx:
                parse_completed(value, 0, SCHEMA, MODEL)
            self.assertFalse(ctx.exception.fallback_safe)

    def test_timeout_and_nonzero(self):
        for data, code in ((envelope(),1),(envelope(status="ERROR",finished_reason="print_timeout"),3)):
            with self.assertRaises(AgentError) as ctx:
                parse_completed(data, code, SCHEMA, MODEL)
            self.assertFalse(ctx.exception.fallback_safe)

    def test_real_cli_false_success_timeout(self):
        with self.assertRaises(AgentError) as ctx:
            parse_completed(envelope(status="SUCCESS",finished_reason="print_timeout",
                                      response="",structured_output=None),0,SCHEMA,MODEL)
        self.assertEqual(ctx.exception.code,"agent_timeout")
        self.assertFalse(ctx.exception.fallback_safe)

    def test_session_and_tool_integrity(self):
        events = envelope().splitlines()
        init = json.loads(events[0])
        step = json.loads(events[1])
        for change in (
            {"step_type":"tool","tool_name":"run_command"},
            {"step_type":"user_input","step_index":9},
            {"conversation_id":"different-session"},
        ):
            altered = json.loads(events[1])
            altered["step_update"].update(change)
            with self.assertRaises(AgentError):
                parse_completed("\n".join(events[:2]+[json.dumps(altered)]+events[2:]),0,SCHEMA,MODEL)
        init["init"]["model"]="different-model"
        with self.assertRaises(AgentError):
            parse_completed("\n".join([json.dumps(init)]+events[1:]),0,SCHEMA,MODEL)

    def test_preflight(self):
        for task, model in (("arbitrary",MODEL),(TASK,"unknown"),(TASK,MODEL)):
            with self.assertRaises(AgentError) as ctx:
                run_assignment(task,"fixture",SCHEMA,executable="/nonexistent/agy",model=model)
            self.assertTrue(ctx.exception.fallback_safe)

    def test_mock_cli_subprocess(self):
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td)/"fake-agy"
            body = """import json, os, pathlib, sys
a=sys.argv[1:]
assert '--dangerously-skip-permissions' not in a
assert '--continue' not in a
assert '--sandbox' in a
assert '--disable-slash-commands' in a
assert '--mode' not in a
assert a[a.index('--model')+1]=='gemini-4-neon-high'
assert 'synthetic-marker' not in ' '.join(a)
assert 'GOOGLE_API_KEY' not in os.environ and 'CRM_DB' not in os.environ
assert pathlib.Path.cwd().name.startswith('lanjing-neon-agent-')
settings=json.loads(a[a.index('--settings')+1])
assert settings['useG1Credits'] is False
assert '--json-schema' not in a
assert pathlib.Path('.agents/hooks.json').is_file()
d=settings['permissions']['deny']
assert all(x in d for x in ['command(*)','mcp(*)','read_file(*)','read_url(*)'])
events=[json.loads(line) for line in %r.splitlines()]
events[0]['init']['cwd']=os.getcwd()
events[0]['init']['tools']=%r
print(json.dumps(events[0]),flush=True)
msg=json.loads(sys.stdin.read())
assert msg['event']=='user' and 'synthetic-marker' in msg['message']['content']
assert 'Return exactly one JSON object' in msg['message']['content']
for event in events[1:]:print(json.dumps(event),flush=True)
""" % (envelope(structured_output=None,json_schema=None),["finish","search_web","new_builtin_fixture"])
            binary.write_text("#!"+sys.executable+"\n"+body)
            binary.chmod(0o700)
            with patch.dict(os.environ, {"GOOGLE_API_KEY":"fixture","CRM_DB":"fixture"}),patch("antigravity_agent_transport.verify_inventory"):
                result=run_assignment(TASK,"synthetic-marker",SCHEMA,executable=binary,timeout_seconds=10)
            self.assertEqual(result.result["answer"],"fixture")

    def test_init_rejects_unknown_tool_before_payload(self):
        with tempfile.TemporaryDirectory() as td:
            event=json.loads(envelope().splitlines()[0])
            event["init"].update(cwd=td,tools=["finish","search_web","new_builtin_fixture"])
            verify_init(event,td,MODEL)
            event["init"]["tools"].append("mcp_unapproved_fixture")
            with self.assertRaises(AgentError) as err:verify_init(event,td,MODEL)
            self.assertFalse(err.exception.started)
            marker=Path(td)/"received"
            binary=Path(td)/"fake-agy"
            body="""import json,os,pathlib,sys
e=%r
e['init']['cwd']=os.getcwd()
print(json.dumps(e),flush=True)
if sys.stdin.buffer.read():pathlib.Path(%r).write_text('received')
""" % (event,str(marker))
            binary.write_text("#!"+sys.executable+"\n"+body);binary.chmod(0o700)
            with patch("antigravity_agent_transport.verify_inventory"):
                with self.assertRaises(AgentError) as err:
                    run_assignment(TASK,"must-not-be-sent",SCHEMA,executable=binary,timeout_seconds=10)
            self.assertFalse(err.exception.started)
            self.assertFalse(marker.exists())

    def test_task_catalog(self):
        self.assertIn("research_prospect_business_v2",TASKS)
        self.assertIn("discover_procurement_contacts_v1",TASKS)
        self.assertIn("analyze_customer_reply_v1",TASKS)
        self.assertEqual(len(MODELS),4)

    def test_verify_inventory_cache_and_stage_timings(self):
        from antigravity_agent_transport import clear_inventory_cache,verify_inventory
        with tempfile.TemporaryDirectory() as td:
            marker=Path(td)/"calls.log"
            binary=Path(td)/"fake-agy"
            script="""import pathlib,sys
pathlib.Path(%r).open("a").write(" ".join(sys.argv[1:])+"\\n")
args=sys.argv[1:]
if args==["mcp","list"]:
    print("No MCP servers configured.")
elif args==["plugin","list"]:
    print("No plugins installed.")
elif args==["agents"]:
    print("")
""" % str(marker)
            binary.write_text("#!"+sys.executable+"\n"+script);binary.chmod(0o700)
            env={"HOME":td}
            clear_inventory_cache()
            first=verify_inventory(binary,td,env,use_cache=True)
            # Writing unrelated brain/ files under .gemini/antigravity-cli must not bust cache.
            (Path(td)/".gemini"/"antigravity-cli"/"brain"/"run-1").mkdir(parents=True)
            second=verify_inventory(binary,td,env,use_cache=True)
            self.assertFalse(first)
            self.assertTrue(second)
            self.assertEqual(len(marker.read_text().splitlines()),3)
            clear_inventory_cache()
            third=verify_inventory(binary,td,env,use_cache=True)
            self.assertFalse(third)
            self.assertEqual(len(marker.read_text().splitlines()),6)

    def test_resolve_agy_home_isolates_from_user_plugins_and_fails_closed(self):
        from antigravity_agent_transport import AgentError, clear_inventory_cache, resolve_agy_home, verify_inventory
        with tempfile.TemporaryDirectory() as user_home, tempfile.TemporaryDirectory() as crm_home:
            # Pollute user_home with a plugin; keep crm_home clean.
            (Path(user_home) / ".gemini" / "config" / "plugins" / "some-plugin").mkdir(parents=True)
            (Path(user_home) / ".gemini" / "config" / "plugins" / "some-plugin" / "plugin.json").write_text("{}")
            # Without override, user_home fails verify_inventory
            self.assertEqual(resolve_agy_home({"HOME": user_home}), user_home)
            with self.assertRaises(AgentError) as ctx_err:
                verify_inventory("/bin/echo", user_home, {"HOME": user_home}, use_cache=False)
            self.assertEqual(ctx_err.exception.code, "agent_inherited_customization")

            # With CRM_AGY_HOME pointing to clean crm_home, resolves cleanly and passes inventory
            resolved = resolve_agy_home({"HOME": user_home, "CRM_AGY_HOME": crm_home})
            self.assertEqual(resolved, crm_home)
            binary = Path(crm_home) / "fake-agy"
            binary.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "a=sys.argv[1:]\n"
                "print('No MCP servers configured.' if a==['mcp','list'] else 'No plugins installed.' if a==['plugin','list'] else '')\n"
            )
            binary.chmod(0o700)
            clear_inventory_cache()
            verify_inventory(binary, crm_home, {"HOME": resolved}, use_cache=False)

            # Polluting crm_home itself still fails closed
            (Path(crm_home) / ".gemini" / "config" / "plugins" / "bad").mkdir(parents=True)
            (Path(crm_home) / ".gemini" / "config" / "plugins" / "bad" / "p.json").write_text("{}")
            with self.assertRaises(AgentError) as ctx_err2:
                verify_inventory(binary, crm_home, {"HOME": resolved}, use_cache=False)
            self.assertEqual(ctx_err2.exception.code, "agent_inherited_customization")

            # Invalid / relative / missing / symlinked CRM_AGY_HOME fail closed
            for bad in ("relative/path", str(Path(crm_home) / "does-not-exist")):
                with self.assertRaises(AgentError) as bad_err:
                    resolve_agy_home({"HOME": user_home, "CRM_AGY_HOME": bad})
                self.assertEqual(bad_err.exception.code, "agent_invalid_home_override")
            link = Path(user_home) / "home-link"
            link.symlink_to(crm_home)
            with self.assertRaises(AgentError) as sym_err:
                resolve_agy_home({"HOME": user_home, "CRM_AGY_HOME": str(link)})
            self.assertEqual(sym_err.exception.code, "agent_invalid_home_override")


if __name__ == "__main__":
    unittest.main()
