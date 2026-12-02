"""Synthetic research transport acceptance, no network or business data."""
import json
import unittest

from antigravity_research_transport import parse_research,verify_original_quote
from antigravity_agent_transport import AgentError
from antigravity_public_tool import EAGER,tool_fingerprint,gate
import tempfile
from pathlib import Path

URL="https://www.iana.org/help/example-domains"
MODEL="gemini-4-neon-high"
CID="fixture"
SCOPE={"allowed_hosts":["www.iana.org"],"search_queries":["IANA Example Domains"],"max_searches":1,"max_reads":1}
SCHEMA={"type":"object","properties":{"answer":{"type":"string"},"source_url":{"type":"string"},"evidence_quote":{"type":"string"}},"required":["answer","source_url","evidence_quote"],"additionalProperties":False}
RESULT={"answer":"Synthetic documentation","source_url":URL,"evidence_quote":"Literal original."}
ORIGINAL={"status":"opened_original","url":URL,"final_url":URL,"body_sha256":"a"*64,"excerpt":"Literal original. Other text."}
SEARCH="allow:search:"+tool_fingerprint("search_web",{"query":"IANA Example Domains"})
READ="allow:read:"+tool_fingerprint(EAGER,{"url":URL})


def events(**changes):
    init={"event":"init","conversation_id":CID,"init":{"model":MODEL,"permission_mode":"request-review"}}
    def step(idx,typ,**fields):
        return {"event":"step_update","step_update":{"conversation_id":CID,"step_index":idx,"step_type":typ,**fields}}
    rows=[init,step(0,"user_input",state="DONE")]
    for idx,name,args in ((2,"search_web",{"query":"IANA Example Domains"}),(4,EAGER,{"url":URL})):
        for state in ("ACTIVE","DONE"):
            rows.append(step(idx,"tool",state=state,tool_name=name,tool_info={"name":name,"parameters":args}))
    final={"conversation_id":CID,"status":"SUCCESS","response":json.dumps(RESULT),"num_turns":1,
           "duration_seconds":2.0,"usage":{"input_tokens":10,"output_tokens":2,"thinking_tokens":1,"cache_read_tokens":0,"total_tokens":12},**changes}
    return rows+[{"event":"result","result":final}]


def parse(rows=None,**changes):
    args={"exit_code":0,"schema":SCHEMA,"model":MODEL,"scope":SCOPE,"hook_budget":[SEARCH,READ],"read_budget":["read"],"originals":[ORIGINAL],**changes}
    return parse_research("\n".join(json.dumps(e) for e in (events() if rows is None else rows)),**args)


class ResearchTransportTests(unittest.TestCase):
    def test_single_final_and_original_binding(self):
        result=parse()
        self.assertEqual(result.agent.result,RESULT)
        self.assertEqual((result.searches,result.reads),(1,1))
        self.assertTrue(verify_original_quote(result,URL,"Literal original."))
        self.assertFalse(verify_original_quote(result,URL,"invented"))
        self.assertFalse(verify_original_quote(result,"https://www.iana.org/other","Literal original."))

    def test_reject_duplicate_json_and_schema_repair_turns(self):
        for row in (events(response=json.dumps(RESULT)*2),events(num_turns=4),
                    events(finished_reason="print_timeout"),events(response='{"answer":"x"}')):
            with self.assertRaises(AgentError):parse(row)

    def test_presentation_only_json_fence_preserves_evidence(self):
        fenced="\x60\x60\x60json\n"+json.dumps(RESULT)+"\n\x60\x60\x60"
        result=parse(events(response=fenced))
        self.assertEqual(result.agent.result,RESULT)
        self.assertTrue(verify_original_quote(result,URL,"Literal original."))
        with self.assertRaises(AgentError):parse(events(response=fenced+"\n"+fenced))

    def test_budget_and_ledger_mismatch(self):
        for kwargs in ({"hook_budget":[SEARCH]},{"read_budget":[]},{"originals":[]},
                       {"originals":[{**ORIGINAL,"url":"https://example.org/"}]},
                       {"exit_code":3}):
            with self.assertRaises(AgentError):parse(**kwargs)

    def test_denied_attempt_is_not_a_spent_budget_or_invalid_result(self):
        rows=events()
        params={"query":"outside scope"}
        denied=[]
        for state in ("ACTIVE","ERROR"):
            denied.append({"event":"step_update","step_update":{"conversation_id":CID,
                "step_index":8,"step_type":"tool","state":state,"tool_name":"search_web",
                "tool_info":{"name":"search_web","parameters":params}}})
        rows[-1:-1]=denied
        with tempfile.TemporaryDirectory() as td:
            ledger=Path(td)/"budget"
            for name,args in (("search_web",{"query":"IANA Example Domains"}),(EAGER,{"url":URL}),
                              ("search_web",params)):
                decision=gate({"hookEventName":"PreToolUse","toolCall":{"name":name,"args":args}},SCOPE,ledger)
            self.assertEqual(decision["decision"],"deny")
            hooks=ledger.read_text().splitlines()
        result=parse(rows,hook_budget=hooks)
        self.assertEqual((result.search_attempts,result.read_attempts),(1,1))
        with self.assertRaises(AgentError):parse(rows,hook_budget=hooks[:-1])
        rows[-2]["step_update"]["state"]="DONE"
        with self.assertRaises(AgentError):parse(rows,hook_budget=hooks)

    def test_approved_read_that_never_reaches_reader_does_not_count(self):
        rows=events()
        rows[-2]["step_update"]["state"]="ERROR"
        result=parse(rows,originals=[],read_budget=[])
        self.assertEqual((result.read_attempts,result.reads),(0,0))
        self.assertEqual(parse(rows,originals=[],read_budget=["read"]).read_attempts,1)

    def test_tool_scope_and_session(self):
        for field,value in (("tool_name","run_command"),("conversation_id","other")):
            rows=events();rows[2]["step_update"][field]=value
            with self.assertRaises(AgentError):parse(rows)
        rows=events();rows.insert(-1,{"event":"step_update","step_update":{"conversation_id":CID,"step_index":8,"step_type":"user_input"}})
        with self.assertRaises(AgentError):parse(rows)

    def test_canonical_trailing_slash_in_original_matches_bare_origin_call(self):
        bare="https://www.iana.org"
        canon="https://www.iana.org/"
        rows=events()
        for row in rows:
            st=row.get("step_update") or {}
            if st.get("tool_name")==EAGER:
                st["tool_info"]={"name":EAGER,"parameters":{"url":bare}}
        read_bare="allow:read:"+tool_fingerprint(EAGER,{"url":bare})
        orig={**ORIGINAL,"url":canon,"final_url":canon}
        result=parse(rows,hook_budget=[SEARCH,read_bare],originals=[orig])
        self.assertEqual((result.searches,result.reads),(1,1))
        self.assertTrue(verify_original_quote(result,canon,"Literal original."))

if __name__=="__main__":unittest.main()
