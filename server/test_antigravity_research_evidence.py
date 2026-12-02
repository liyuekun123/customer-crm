"""No network, credentials, real customers, model calls or production writes."""
import json
import unittest
from unittest.mock import Mock, patch

from agent_web_tools import Fetched, WebToolError
from antigravity_research_evidence import (
    PublicSourceReader, ResearchEvidenceError, search_activity, _verified_public_dns,
)

CID="fixture-session"
MODEL="gemini-4-neon-high"
URL="https://www.iana.org/help/example-domains"
QUOTE="These domains may be used as illustrative examples."


def events(state="DONE",tool="search_web",extra=None,**result_fields):
    init={"event":"init","conversation_id":CID,"init":{"model":MODEL,
            "permission_mode":"request-review"}}
    def step(kind,idx,**fields):
        return {"event":"step_update","step_update":{"conversation_id":CID,
            "step_type":kind,"step_index":idx,**fields}}
    args={"query":"IANA Example Domains"}
    info={"name":tool,"parameters":args}
    final={"conversation_id":CID,"status":"SUCCESS","num_turns":1,**result_fields}
    return [init,step("user_input",0,state="DONE"),
            step("tool",2,state="ACTIVE",tool_name=tool,tool_info=info),
            step("tool",2,state=state,tool_name=tool,tool_info=info),
            *(extra or []),{"event":"result","result":final}]


def parse(rows,**kwargs):
    return search_activity("\n".join(json.dumps(row) for row in rows),model=MODEL,**{"exit_code":0,**kwargs})


class NativeResearchTests(unittest.TestCase):
    def test_search_is_not_original_read(self):
        report=parse(events())
        self.assertEqual(report.searches_attempted,1)
        self.assertEqual(report.searches_completed,1)
        self.assertEqual(report.original_reads_reported,0)

    def test_denied_search_not_counted_completed(self):
        report=parse(events("ERROR"))
        self.assertEqual(report.searches_failed,1)
        self.assertEqual(report.searches_completed,0)

    def test_tool_scope_and_terminal_status(self):
        for rows in (events(tool="call_mcp_tool"),events(tool="read_url_content"),
                     events(tool="run_command"),events("ACTIVE"),
                     events(finished_reason="print_timeout"),events(num_turns=2)):
            with self.assertRaises(ResearchEvidenceError):parse(rows)
        with self.assertRaises(ResearchEvidenceError):parse(events(),max_searches=0)
        with self.assertRaises(ResearchEvidenceError):parse(events(),exit_code=3)

    def test_cross_session_and_unbound_step(self):
        rows=events()
        rows[3]["step_update"]["conversation_id"]="other"
        with self.assertRaises(ResearchEvidenceError):parse(rows)
        rows=events()
        rows.pop(2)
        with self.assertRaises(ResearchEvidenceError):parse(rows)

    def test_bound_original_and_exact_quote(self):
        network=Mock()
        network.fetch.return_value=Fetched(URL,URL,("<html><body>"+QUOTE+"</body></html>").encode(),
                                           "text/html","2026-12-02T00:00:00Z")
        reader=PublicSourceReader({"www.iana.org"},max_reads=1,network=network)
        self.assertFalse(reader.verify_quote(URL,QUOTE))
        page=reader.read(URL)
        self.assertTrue(reader.verify_quote(URL,QUOTE))
        self.assertFalse(reader.verify_quote(URL,"Invented quotation"))
        self.assertFalse(reader.verify_quote("https://www.iana.org/other",QUOTE))
        self.assertEqual(len(page.body_sha256),64)
        self.assertIs(reader.read(URL),page)
        network.fetch.assert_called_once()
        gate=network.fetch.call_args.kwargs["authorize"]
        self.assertFalse(gate("https://other.example/path"))
        self.assertFalse(gate("https://www.iana.org@other.example/path"))
        self.assertFalse(gate("https://127.0.0.1/"))
        self.assertFalse(gate("https://www.iana.org/path?secret=x"))
        with self.assertRaises(ResearchEvidenceError):
            reader.read("https://www.iana.org/another")

    def test_exact_secondary_page_cannot_expand_host_or_redirect(self):
        net=Mock()
        url="https://directory.example/company/synthetic"
        other="https://directory.example/company/another"
        net.fetch.return_value=Fetched(url,url,b"Verified original","text/plain","now")
        reader=PublicSourceReader({"www.iana.org"},network=net,allowed_urls=[url])
        self.assertEqual(reader.read(url).excerpt,"Verified original")
        self.assertFalse(net.fetch.call_args.kwargs["authorize"](other))
        with self.assertRaises(ResearchEvidenceError):reader.read(other)
        net.fetch.return_value=Fetched(url,other,b"Unapproved redirect","text/plain","now")
        reader=PublicSourceReader({"www.iana.org"},network=net,allowed_urls=[url])
        with self.assertRaises(ResearchEvidenceError):reader.read(url)
        self.assertFalse(reader.verify_quote(url,"Unapproved redirect"))

    def test_failed_fetch_charged_and_no_redirect_evidence(self):
        net=Mock()
        net.fetch.side_effect=WebToolError("nonpublic_dns")
        reader=PublicSourceReader({"www.iana.org"},max_reads=1,network=net)
        with self.assertRaises(WebToolError):reader.read(URL)
        with self.assertRaises(ResearchEvidenceError):reader.read(URL)
        self.assertFalse(reader.verify_quote(URL,QUOTE))
        net=Mock()
        net.fetch.return_value=Fetched(URL,"https://other.example/",b"fixture","text/plain","now")
        reader=PublicSourceReader({"www.iana.org"},network=net)
        with self.assertRaises(ResearchEvidenceError):reader.read(URL)
        self.assertFalse(reader.verify_quote(URL,"fixture"))

    def test_reuses_verified_fake_ip_resolver(self):
        import provider_profiles as network
        with patch.object(network.socket,"getaddrinfo",return_value=[
                (None,None,None,None,("198.18.1.182",443))]),patch.object(
                network,"_public_dns_answers",return_value=["192.0.43.8"]) as dns:
            self.assertEqual(_verified_public_dns("www.iana.org"),["192.0.43.8"])
            dns.assert_called_once_with("www.iana.org")
        with patch.object(network.socket,"getaddrinfo",return_value=[
                (None,None,None,None,("192.168.1.1",443))]),patch.object(
                network,"_public_dns_answers") as dns:
            with self.assertRaises(ValueError):_verified_public_dns("www.iana.org")
            dns.assert_not_called()


if __name__=="__main__":
    unittest.main()
