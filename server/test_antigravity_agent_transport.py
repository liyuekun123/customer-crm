import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from antigravity_agent_transport import AgentError, MODELS, TASKS, parse_completed, run_assignment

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
    return json.dumps({"event":"result","result":result})


class TransportTests(unittest.TestCase):
    def test_success(self):
        result = parse_completed('{"event":"init"}\n' + envelope(), 0, SCHEMA, MODEL)
        self.assertEqual(result.result, {"answer":"fixture"})
        self.assertEqual(result.usage["total_tokens"], 110)

    def test_fail_closed(self):
        for value in ("", "not json", envelope(status="RUNNING"), envelope(status="ERROR"),
                      envelope(num_turns=2), envelope(structured_output=None),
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
assert a[a.index('--mode')+1]=='plan'
assert a[a.index('--model')+1]=='gemini-4-neon-high'
assert 'synthetic-marker' not in ' '.join(a)
assert 'GOOGLE_API_KEY' not in os.environ and 'CRM_DB' not in os.environ
assert pathlib.Path.cwd().name.startswith('lanjing-neon-agent-')
d=json.loads(a[a.index('--settings')+1])['permissions']['deny']
assert all(x in d for x in ['command(*)','mcp(*)','read_file(*)','read_url(*)'])
msg=json.loads(sys.stdin.read())
assert msg['event']=='user' and 'synthetic-marker' in msg['message']['content']
print(%r)
""" % envelope()
            binary.write_text("#!"+sys.executable+"\n"+body)
            binary.chmod(0o700)
            with patch.dict(os.environ, {"GOOGLE_API_KEY":"fixture","CRM_DB":"fixture"}):
                result=run_assignment(TASK,"synthetic-marker",SCHEMA,executable=binary,timeout_seconds=10)
            self.assertEqual(result.result["answer"],"fixture")

    def test_task_catalog(self):
        self.assertIn("research_prospect_business_v2",TASKS)
        self.assertIn("discover_procurement_contacts_v1",TASKS)
        self.assertIn("analyze_customer_reply_v1",TASKS)
        self.assertEqual(len(MODELS),4)


if __name__ == "__main__":
    unittest.main()
