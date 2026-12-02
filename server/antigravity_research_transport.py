"""Isolated native research execution; not yet a production Provider route.

agy 1.5.21's internal schema repair can concatenate answers and inject user
turns after tools. Request one JSON object and validate locally instead.
No arbitrary execution tool, API proxy, retries, or business write authority.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from agent_provider_adapter import strict_json, validate_value, ProtocolError
from agent_web_tools import safe_url
from antigravity_agent_transport import AgentError, AgentResult, DENY, MODELS, MAX_BYTES, USAGE, fail, session_settings, inspect_stderr, verify_inventory, configure_tool_gate, await_init, stop_process, terminal_json
from antigravity_public_tool import SERVER, TOOL, EAGER, valid_url, valid_search, parse_scope, normalized_args, tool_fingerprint

@dataclass(frozen=True)
class ResearchResult:
    agent: AgentResult
    searches: int
    reads: int
    originals: tuple
    search_attempts: int = 0
    read_attempts: int = 0
    stage_timings_ms: dict | None = None


def parse_research(stdout, exit_code, schema, model, scope, hook_budget, read_budget, originals):
    """Validate one user assignment, tool events, trusted ledger and final JSON."""
    if exit_code or not isinstance(stdout,str) or len(stdout.encode())>MAX_BYTES:
        raise fail("research_failed_or_oversize")
    init=None
    final=None
    inputs=set()
    calls={}
    try:
        for line in stdout.splitlines():
            if not line.strip():continue
            e=strict_json(line)
            if not isinstance(e,dict) or final is not None:raise fail("research_event_order")
            kind=e.get("event")
            if kind=="init":
                if init is not None or inputs or calls:raise fail("research_duplicate_init")
                meta=e.get("init")
                if not isinstance(meta,dict) or meta.get("model")!=model or meta.get("permission_mode")!="request-review":
                    raise fail("research_wrong_model_or_permissions")
                if not isinstance(e.get("conversation_id"),str) or not e["conversation_id"]:
                    raise fail("research_missing_session")
                init=e
            elif kind=="step_update":
                st=e.get("step_update")
                if not init or not isinstance(st,dict) or st.get("conversation_id")!=init["conversation_id"]:
                    raise fail("research_cross_session")
                idx=st.get("step_index")
                if type(idx) is not int or idx<0:raise fail("research_invalid_step")
                if st.get("step_type")=="user_input":inputs.add(idx)
                if st.get("subagent_info"):raise fail("research_delegation")
                if st.get("step_type")!="tool" and not st.get("tool_name") and not st.get("tool_info"):continue
                info=st.get("tool_info")
                name=st.get("tool_name")
                if not isinstance(info,dict) or info.get("name")!=name:raise fail("research_tool_shape")
                args=normalized_args(info.get("parameters"))
                fingerprint=tool_fingerprint(name,args)
                label=None;value=None
                if name=="search_web":
                    if valid_search(args,scope):
                        label="search"; value=args["query"]
                elif name==EAGER and valid_url(args,scope):
                    label="read";value=safe_url(args["url"])
                state=st.get("state")
                if state=="ACTIVE":
                    if idx in calls:raise fail("research_duplicate_call")
                    calls[idx]=(label,value,state,fingerprint)
                elif state in ("DONE","ERROR"):
                    if calls.get(idx)!=(label,value,"ACTIVE",fingerprint) or (state=="DONE" and (info.get("error") or label is None)):
                        raise fail("research_tool_transition")
                    calls[idx]=(label,value,state,fingerprint)
                else:raise fail("research_tool_state")
            elif kind=="result":
                final=e.get("result")
                if not isinstance(final,dict):raise fail("research_terminal_shape")
            else:raise fail("research_unknown_event")
        if (not init or not final or final.get("conversation_id")!=init["conversation_id"]
            or final.get("status")!="SUCCESS" or final.get("error")
            or final.get("finished_reason") not in (None,"","stop","completed")
            or final.get("num_turns")!=1 or len(inputs)!=1 or any(c[2]=="ACTIVE" for c in calls.values())):
            raise fail("research_incomplete")
        # The actual response must be ONE JSON object; no extraction, repairs,
        # duplicate concatenation, or second model invocation.
        result=terminal_json(final.get("response"))
        if not isinstance(result,dict):raise fail("research_result_not_object")
        validate_value(result,schema)
        # Compare against the trusted hook decisions, not all model proposals.
        # DONE must have an exact approval; ERROR may have been denied before
        # execution. Every decision and event must still be accounted for.
        pending=Counter(hook_budget)
        approved=Counter()
        for label,value,state,fingerprint in sorted(calls.values(),key=lambda c:c[2]!="DONE"):
            allow="allow:"+str(label)+":"+fingerprint
            deny="deny:"+fingerprint
            if label is not None and pending[allow]>0:
                pending[allow]-=1
                approved[label]+=1
            elif state=="ERROR" and pending[deny]>0:
                pending[deny]-=1
            else:
                raise fail("research_budget_receipt_mismatch")
        good_reads=Counter(c[1] for c in calls.values() if c[0]=="read" and c[2]=="DONE")
        if (any(pending.values()) or approved["search"]>scope["max_searches"]
                or approved["read"]>scope["max_reads"]
                or any(x!="read" for x in read_budget)
                or not sum(good_reads.values())<=len(read_budget)<=approved["read"]):
            raise fail("research_budget_receipt_mismatch")
        if len(originals)>scope["max_reads"]:raise fail("research_ledger_oversize")
        actual=Counter()
        for row in originals:
            if (not isinstance(row,dict) or row.get("status")!="opened_original"
                or not valid_url({"url":row.get("url")},scope)
                or not valid_url({"url":row.get("final_url")},scope)
                or not isinstance(row.get("excerpt"),str) or not row["excerpt"].strip()
                or not isinstance(row.get("body_sha256"),str)
                or not re.fullmatch(r"[0-9a-f]{64}",row["body_sha256"])):
                raise fail("research_original_shape")
            actual[safe_url(row["url"])]+=1
        if actual!=good_reads:raise fail("research_original_receipt_mismatch")
        usage=final.get("usage")
        duration=final.get("duration_seconds")
        if (not isinstance(usage,dict) or any(type(usage.get(k)) is not int or usage[k]<0 for k in USAGE)
            or type(duration) not in (int,float) or not math.isfinite(duration) or duration<0):
            raise fail("research_usage_or_duration")
    except (ProtocolError,TypeError,UnicodeError,RecursionError) as exc:
        raise fail("research_invalid_protocol") from exc
    agent=AgentResult(result,init["conversation_id"],{k:usage[k] for k in USAGE},float(duration),model)
    return ResearchResult(agent,sum(c[0]=="search" and c[2]=="DONE" for c in calls.values()),
                          sum(good_reads.values()),tuple(originals),approved["search"],len(read_budget))


def verify_original_quote(result,url,quote):
    if not isinstance(url,str) or not isinstance(quote,str) or not quote.strip():return False
    return any(row["url"]==url and " ".join(quote.split()) in " ".join(row["excerpt"].split())
               for row in result.originals)


def run_isolated(assignment,schema,scope,*,executable,model="gemini-4-neon-high",timeout_seconds=120):
    """Trusted engineering caller only. Exact pre-authorized public scope.

    This is not the production dynamic research contract. Do not use actual
    customer inputs until isolation, retention and admission gates pass.
    """
    if model not in MODELS or type(timeout_seconds) is not int or not 1<=timeout_seconds<=900:
        raise AgentError("research_invalid_settings",started=False)
    if not isinstance(assignment,str) or not assignment.strip() or not isinstance(schema,dict) or schema.get("type")!="object":
        raise AgentError("research_invalid_input",started=False)
    exe=Path(executable)
    if not exe.is_absolute() or not exe.is_file() or not os.access(exe,os.X_OK):
        raise AgentError("research_executable_unavailable",started=False)
    payload=(json.dumps({"event":"user","message":{"content":assignment+
        "\nReturn exactly one JSON object with no markdown or extra text. Schema: "+
        json.dumps(schema,ensure_ascii=False,allow_nan=False)}},ensure_ascii=False,allow_nan=False)+"\n").encode()
    if len(payload)>2*1024*1024:raise AgentError("research_input_oversize",started=False)
    env={k:os.environ[k] for k in (
        "HOME","USER","LOGNAME","LANG","LC_ALL","TMPDIR",
        "CRM_CHROME_CDP_URL","CRM_CHROME_CDP_PORTS","CRM_CHROME_CDP_ENABLED","CRM_TEST_MODE",
    ) if k in os.environ}
    env["PATH"]="/usr/bin:/bin:/usr/sbin:/sbin"
    script=Path(__file__).with_name("antigravity_public_tool.py").resolve()
    timings={}
    with tempfile.TemporaryDirectory(prefix="lanjing-neon-research-") as td:
        t0=time.monotonic()
        try:
            cache_hit=bool(verify_inventory(exe,td,env))
        except AgentError as exc:
            timings["inventory_verify_ms"]=round((time.monotonic()-t0)*1000,2)
            exc.stage_timings_ms=dict(timings)
            raise
        timings["inventory_verify_ms"]=round((time.monotonic()-t0)*1000,2)
        timings["inventory_cache_hit"]=cache_hit
        t_setup=time.monotonic()
        root=Path(td);d=root/".agents"
        scope_path,budget=configure_tool_gate(root,scope)
        ledger=root/"original.jsonl"
        parse_scope(scope_path)
        if scope["max_reads"]:
            (d/"mcp_config.json").write_text(json.dumps({"mcpServers":{SERVER:{
                "command":sys.executable,"args":["-B",str(script),"serve",str(scope_path),str(ledger)],
                "cwd":td,"enabledTools":[TOOL],"tools":{TOOL:{"eager":True,"background":"off"}},"timeoutSeconds":20}}}))
        timings["scope_setup_ms"]=round((time.monotonic()-t_setup)*1000,2)
        settings=session_settings(deny=[x for x in DENY if x!="mcp(*)"] if scope["max_reads"] else DENY,
            allow=["mcp("+SERVER+"/"+TOOL+")"] if scope["max_reads"] else [])
        cmd=[str(exe),"--input-format","stream-json","--output-format","stream-json","--model",model,
             "--sandbox","--disable-slash-commands","--settings",json.dumps(settings),"--print-timeout",f"{timeout_seconds}s"]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            t_spawn=time.monotonic()
            try:
                proc=subprocess.Popen(cmd,cwd=td,env=env,stdin=subprocess.PIPE,stdout=output,
                    stderr=errors,start_new_session=True)
            except OSError:raise AgentError("research_start_failed",started=False,stage_timings_ms=dict(timings)) from None
            try:
                await_init(proc,output,td,model,optional_tools=[EAGER] if scope["max_reads"] else [])
            except AgentError as exc:
                timings["cli_init_ms"]=round((time.monotonic()-t_spawn)*1000,2)
                exc.stage_timings_ms=dict(timings)
                stop_process(proc)
                if proc.stdin:proc.stdin.close()
                raise
            timings["cli_init_ms"]=round((time.monotonic()-t_spawn)*1000,2)
            t_comm=time.monotonic()
            try:proc.communicate(payload,timeout=timeout_seconds+5)
            except (subprocess.TimeoutExpired,OSError) as exc:
                timings["communicate_ms"]=round((time.monotonic()-t_comm)*1000,2)
                try:os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError:pass
                proc.wait()
                raise fail("research_process_timeout" if isinstance(exc,subprocess.TimeoutExpired)
                           else "research_process_io",stage_timings_ms=dict(timings)) from None
            timings["communicate_ms"]=round((time.monotonic()-t_comm)*1000,2)
            failure=inspect_stderr(errors,proc.returncode)
            if failure:raise fail(failure,stage_timings_ms=dict(timings))
            output.seek(0,os.SEEK_END)
            if output.tell()>MAX_BYTES:raise fail("research_output_oversize",stage_timings_ms=dict(timings))
            output.seek(0);stdout=output.read().decode("utf-8",errors="strict")
        def read_state(path,limit):
            if not path.exists():return []
            if path.stat().st_size>limit:raise fail("research_state_oversize",stage_timings_ms=dict(timings))
            return path.read_text(encoding="utf-8").splitlines()
        t_parse=time.monotonic()
        try:
            parsed=parse_research(stdout,proc.returncode,schema,model,scope,
                read_state(budget,32769),read_state(ledger.with_name(ledger.name+".budget"),4096),
                [strict_json(line) for line in read_state(ledger,MAX_BYTES)])
        except AgentError as exc:
            timings["parse_ms"]=round((time.monotonic()-t_parse)*1000,2)
            exc.stage_timings_ms=dict(timings)
            raise
        timings["parse_ms"]=round((time.monotonic()-t_parse)*1000,2)
        return ResearchResult(parsed.agent,parsed.searches,parsed.reads,parsed.originals,
                              parsed.search_attempts,parsed.read_attempts,stage_timings_ms=dict(timings))
