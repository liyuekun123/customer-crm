"""A06 scoped MCP and pre-tool gate tests, no network or credentials."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from antigravity_public_tool import PublicMCP, gate, EAGER, TOOL
from antigravity_research_evidence import OriginalPage

URL="https://www.iana.org/help/example-domains"
SCOPE={"allowed_hosts":["www.iana.org"],"search_queries":["IANA Example Domains"],
       "max_searches":1,"max_reads":1}


class PublicToolTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)

    def call(self,name,args):
        return gate({"hookEventName":"PreToolUse","toolCall":{"name":name,"args":args}},
                    SCOPE,self.root/"budget")["decision"]

    def test_gate_exact_query_and_budget(self):
        self.assertEqual(self.call("search_web",{"query":"private synthetic"}),"deny")
        self.assertEqual(self.call("search_web",{"query":"IANA Example Domains"}),"allow")
        self.assertEqual(self.call("search_web",{"query":"IANA Example Domains"}),"deny")

    def test_dynamic_public_search_vocabulary(self):
        from antigravity_public_tool import valid_search,validate_scope
        scope=validate_scope({**SCOPE,"search_queries":["IANA","Example Domains official"],
                              "dynamic_queries":True})
        self.assertTrue(valid_search({"query":"IANA official Domains"},scope))
        for query in ("Example Domains","Example Domains official","IANA private quote","IANA user@example.com",
                      "IANA site:example.com","IANA\nDomains","IANA https://iana.org"):
            self.assertFalse(valid_search({"query":query},scope))
        with self.assertRaises(ValueError):
            validate_scope({**scope,"search_queries":["IANA","private@example.com"]})
        exact={**scope,"dynamic_queries":False}
        self.assertFalse(valid_search({"query":"IANA official Domains"},exact))
        first=gate({"hookEventName":"PreToolUse","toolCall":{"name":"search_web",
                   "args":{"query":"IANA official Domains"}}},scope,self.root/"dynamic-budget")
        self.assertEqual(first["decision"],"allow")
        second=gate({"hookEventName":"PreToolUse","toolCall":{"name":"search_web",
                    "args":{"query":"IANA Example"}}},scope,self.root/"dynamic-budget")
        self.assertEqual(second["decision"],"deny")

    def test_gate_only_exact_mcp_and_host(self):
        for name,args in (("call_mcp_tool",{"url":URL}),("run_command",{}),
                          ("browser_subagent",{}),("read_url_content",{"url":URL}),
                          (EAGER,{"url":"https://127.0.0.1/"}),(EAGER,{"url":"https://other.example/"}),
                          (EAGER,{"url":URL+"?token=x"}),(EAGER,{"url":URL,"extra":1})):
            self.assertEqual(self.call(name,args),"deny")
        self.assertEqual(self.call(EAGER,{"url":URL}),"allow")
        self.assertEqual(self.call(EAGER,{"url":URL}),"deny")

    def test_mcp_exposes_one_read_tool_and_own_budget(self):
        reader=Mock()
        reader.read.return_value=OriginalPage(URL,URL,"now","a"*64,"Literal text.")
        ledger=self.root/"ledger"
        server=PublicMCP(SCOPE,ledger,reader=reader)
        self.assertEqual(server.dispatch("initialize",{"protocolVersion":"2025-03-26"})["capabilities"],{"tools":{}})
        self.assertEqual([x["name"] for x in server.dispatch("tools/list",{})["tools"]],[TOOL])
        with self.assertRaises(NotImplementedError):server.dispatch("resources/read",{})
        for args in ({"url":"https://other.example/"},{"url":URL,"extra":1}):
            self.assertTrue(server.dispatch("tools/call",{"name":TOOL,"arguments":args})["isError"])
        reader.read.assert_not_called()
        self.assertFalse(server.dispatch("tools/call",{"name":TOOL,"arguments":{"url":URL}})["isError"])
        self.assertTrue(server.dispatch("tools/call",{"name":TOOL,"arguments":{"url":URL}})["isError"])
        reader.read.assert_called_once_with(URL)
        self.assertEqual(json.loads(ledger.read_text())["excerpt"],"Literal text.")

    def test_real_agy_hook_metadata(self):
        self.assertEqual(self.call(EAGER,{"url":URL,"toolSummary":42}),"deny")
        self.assertEqual(self.call(EAGER,{"url":URL,"toolSummary":"read","extra":1}),"deny")
        self.assertEqual(self.call(EAGER,{"url":"https://other.example/","toolSummary":"read"}),"deny")
        self.assertEqual(self.call(EAGER,{"url":URL,"toolSummary":"Read IANA page"}),"allow")
        self.assertEqual(self.call(EAGER,{"url":URL,"toolSummary":"Read again"}),"deny")

    def test_failed_read_not_evidence_and_consumes_budget(self):
        reader=Mock()
        reader.read.side_effect=ValueError("synthetic")
        ledger=self.root/"ledger"
        server=PublicMCP(SCOPE,ledger,reader=reader)
        for _ in range(2):
            self.assertTrue(server.dispatch("tools/call",{"name":TOOL,"arguments":{"url":URL}})["isError"])
        self.assertFalse(ledger.exists())
        reader.read.assert_called_once()

    def test_mcp_reconnect_cannot_reset_read_budget(self):
        reader=Mock()
        reader.read.return_value=OriginalPage(URL,URL,"now","a"*64,"Literal text.")
        ledger=self.root/"ledger"
        request={"name":TOOL,"arguments":{"url":URL}}
        self.assertFalse(PublicMCP(SCOPE,ledger,reader=reader).dispatch("tools/call",request)["isError"])
        self.assertTrue(PublicMCP(SCOPE,ledger,reader=reader).dispatch("tools/call",request)["isError"])
        reader.read.assert_called_once_with(URL)

    def test_gate_accepts_large_user_input_envelope_over_64kb(self):
        import subprocess, sys
        scope_path=self.root/"scope.json"
        budget_path=self.root/"budget.txt"
        scope_path.write_text(json.dumps(SCOPE),encoding="utf-8")
        envelope={"hookEventName":"PreToolUse","lastUserInput":"x"*100_000,
                  "toolCall":{"name":"search_web","args":{"query":"IANA Example Domains"}}}
        script=Path(__file__).with_name("antigravity_public_tool.py").resolve()
        proc=subprocess.run([sys.executable,"-B",str(script),"gate",str(scope_path),str(budget_path)],
                            input=json.dumps(envelope).encode("utf-8"),capture_output=True,check=True)
        self.assertEqual(json.loads(proc.stdout.decode("utf-8")),{"decision":"allow"})
        self.assertEqual(len(budget_path.read_text(encoding="utf-8").splitlines()),1)

    def test_gate_denies_search_with_domain_and_records_query_fingerprint(self):
        from antigravity_public_tool import tool_fingerprint
        budget_path=self.root/"domain-budget.txt"
        decision=gate({"hookEventName":"PreToolUse","toolCall":{"name":"search_web",
                      "args":{"domain":"www.iana.org","query":"IANA Example Domains"}}},
                      SCOPE,budget_path)
        self.assertEqual(decision["decision"],"deny")
        self.assertEqual(decision["reason"],"query_outside_probe_scope")
        expected="deny:"+tool_fingerprint("search_web",{"query":"IANA Example Domains"})
        self.assertEqual(budget_path.read_text(encoding="utf-8").splitlines(),[expected])


if __name__=="__main__":
    unittest.main()
