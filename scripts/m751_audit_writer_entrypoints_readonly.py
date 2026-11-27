"""M751 fail-closed static writer entrypoint inventory, read-only.

AST inventory is not runtime proof. It cannot grant a production cutover.
"""
from __future__ import annotations
import ast
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
LEGACY=ROOT.parent/"luoke-email-mcp"
EXPECTED={
 "scheduler.py":{
  "recover_transport_and_wake_due":"skip_if_held",
  "hydrate":"skip_if_held",
  "enqueue_idempotent":"guarded",
  "enqueue":"guarded",
  "begin_immediate":"guarded",
  "fire":"skip_if_held"},
 "email_service.py":{
  "smtp_send_result":"blocked_result",
  "schedule_add_result":"blocked_result"},
 "mailsmtp.py":{"send_message":"guarded"}}
SINK_METHODS={"sendmail","send_message","send_message_result","send_message_async"}
class AuditError(ValueError):pass

def _decorators(fn):
    found=[]
    for d in fn.decorator_list:
        call=d.func if isinstance(d,ast.Call) else d
        if isinstance(call,ast.Attribute) and isinstance(call.value,ast.Name):
            if call.value.id=="WRITER_GATE":found.append(call.attr)
    return found

def inspect_sources(sources):
    if not isinstance(sources,dict):raise AuditError("Invalid sources")
    blockers=[]; report={}
    for filename,expected in EXPECTED.items():
        source=sources.get(filename)
        if not isinstance(source,str):
            blockers.append(filename+":source_missing")
            continue
        try:tree=ast.parse(source)
        except SyntaxError:
            blockers.append(filename+":invalid_syntax")
            continue
        funcs={n.name:n for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
        found=[]
        for name,decorator in expected.items():
            fn=funcs.get(name)
            if fn is None:
                blockers.append(filename+":"+name+":missing")
            elif decorator not in _decorators(fn):
                blockers.append(filename+":"+name+":gate_missing")
            found.append({"name":name,"decorator":decorator,
                          "static_gate_present":bool(fn and decorator in _decorators(fn))})
        sinks=[]
        for node in ast.walk(tree):
            if not isinstance(node,ast.Call):continue
            fun=node.func
            name=(fun.attr if isinstance(fun,ast.Attribute) else
                  fun.id if isinstance(fun,ast.Name) else "")
            if name in SINK_METHODS:
                sinks.append({"line":node.lineno,"name":name})
        report[filename]={"expected":found,"sink_calls":sinks}
    # A syntactically protected callsite is not enough: decorators may be
    # disabled by configuration or bypassed by other imported modules.
    blockers.extend(["all_smtp_modules_not_exhaustively_proven",
                     "iris_runtime_gate_activation_unproven",
                     "alex_runtime_gate_activation_unproven",
                     "smtp_sendmail_cross_process_lock_unproven",
                     "loaded_source_and_runtime_entrypoints_unproven"])
    return {"ok":True,"phase":"m751_static_writer_entrypoints",
            "files":report,"blockers":sorted(set(blockers)),
            "static_expected_gate_decorators_present":not any(
                x.endswith((":gate_missing",":missing",":source_missing",":invalid_syntax"))
                for x in blockers),
            "all_writer_paths_covered":False,
            "production_switch_ready":False,
            "can_stop_4192":False,"can_send":False,
            "smtp_messages_sent":0,"queue_writes":0,"crm_writes":0}

def audit(root=LEGACY):
    root=Path(root)
    sources={}
    for name in EXPECTED:
        p=root/name
        if p.is_file() and not p.is_symlink() and p.stat().st_size<2_000_000:
            sources[name]=p.read_text(encoding="utf-8")
    return inspect_sources(sources)

if __name__=="__main__":
    if len(sys.argv)!=1:raise SystemExit("No arguments")
    print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
