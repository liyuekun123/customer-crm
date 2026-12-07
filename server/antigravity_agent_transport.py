"""Dormant native full-Agent transport; no production routing or API proxy."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import math
import os
import re
from pathlib import Path
import signal
import shlex
import subprocess
import sys
import tempfile
import threading
import time

from agent_provider_adapter import ProtocolError, strict_json, validate_value
from provider_profiles import TASK_GROUPS

TASKS = frozenset(t for group in TASK_GROUPS.values() for t in group["tasks"])
MODELS = frozenset("gemini-4-neon-" + e for e in ("low", "medium", "high", "xhigh"))
MAX_BYTES = 8 * 1024 * 1024
MAX_ERROR_BYTES = 65536
USAGE = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
# A04 deliberately seals tools. A06 must prove research permissions and SSRF
# protection separately before routing real customer tasks.
DENY = ("read_file(*)", "write_file(*)", "command(*)", "mcp(*)",
        "read_url(*)", "execute_url(*)", "download_url(*)")


@dataclass(frozen=True)
class AgentResult:
    result: dict
    conversation_id: str
    usage: dict
    duration_seconds: float
    model: str
    stage_timings_ms: dict | None = None


class AgentError(RuntimeError):
    def __init__(self, code, *, started, stage_timings_ms=None, detail=None):
        super().__init__(code)
        self.code = code
        self.started = started
        self.fallback_safe = not started
        self.stage_timings_ms = stage_timings_ms
        self.detail = detail


def fail(code, *, stage_timings_ms=None, detail=None):
    return AgentError(code, started=True, stage_timings_ms=stage_timings_ms, detail=detail)


INIT_TIMEOUT_SECONDS = 45.0


def _stderr_snippet(stream, *, limit=240):
    if stream is None:
        return ""
    try:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if size <= 0:
            return ""
        read_start = max(0, size - min(size, MAX_ERROR_BYTES))
        stream.seek(read_start)
        text = stream.read(min(size, MAX_ERROR_BYTES)).decode("utf-8", errors="replace")
        compact = " ".join(text.split())
        if len(compact) > limit:
            compact = compact[-limit:]
        return compact
    except Exception:
        return ""


def resolve_agy_home(source_env=None):
    """Return HOME for the isolated agy subprocess.

    When CRM_AGY_HOME is set, route agy to that dedicated clean home directory
    so user IDE plugins/MCPs in ~/.gemini never collide with CRM's strict
    zero-customization isolation gate. Fails closed if CRM_AGY_HOME is not an
    existing non-symlink absolute directory.
    """
    src = os.environ if source_env is None else source_env
    override = str(src.get("CRM_AGY_HOME") or "").strip()
    if not override:
        return src.get("HOME")
    p = Path(override)
    if not p.is_absolute() or p.is_symlink() or not p.is_dir():
        raise AgentError("agent_invalid_home_override", started=False)
    return str(p)


def session_settings(*,deny=DENY,allow=()):
    """Per-invocation subscription-only settings, never alter user settings."""
    return {"useG1Credits":False,
            "permissions":{"deny":list(deny),"allow":list(allow)}}


INVENTORY_CACHE_TTL_SECONDS = 300.0
_INVENTORY_LOCK = threading.Lock()
_INVENTORY_CACHE: dict[tuple, float] = {}


def clear_inventory_cache() -> None:
    with _INVENTORY_LOCK:
        _INVENTORY_CACHE.clear()


def _inventory_fingerprint(exe, env):
    exe_path = Path(exe)
    exe_st = exe_path.stat()
    home = Path(env["HOME"])
    gemini = home / ".gemini"
    dir_mtimes = []
    for base in (gemini / "config", gemini / "antigravity-cli", gemini):
        for name in ("hooks.json", "customizations.json", "agents", "rules", "skills", "plugins", "mcp_config.json"):
            try:
                dir_mtimes.append((base / name).stat().st_mtime_ns)
            except OSError:
                dir_mtimes.append(None)
    return (
        str(exe_path),
        exe_st.st_mtime_ns,
        exe_st.st_size,
        os.path.realpath(str(home)),
        tuple(dir_mtimes),
    )


def verify_inventory(exe, cwd, env, *, use_cache=True):
    """Reject inherited customization before handing any assignment to CLI.

    Read only presence metadata of documented customization paths and
    compare official inventory commands to the observed empty responses.
    Never expose their output, modify configuration, or read credentials.
    """
    try:
        home = Path(env["HOME"]) / ".gemini"
        for base in (home / "config", home / "antigravity-cli", home):
            for name in ("hooks.json", "customizations.json", "agents", "rules", "skills", "plugins", "mcp_config.json"):
                path = base / name
                if path.is_symlink() or (path.exists() and
                    (any(path.iterdir()) if path.is_dir() else path.stat().st_size > 0)):
                    raise AgentError("agent_inherited_customization", started=False)
        fingerprint = _inventory_fingerprint(exe, env) if use_cache else None
        now = time.monotonic()
        if fingerprint is not None:
            with _INVENTORY_LOCK:
                expires_at = _INVENTORY_CACHE.get(fingerprint)
                if expires_at is not None and now < expires_at:
                    return True
        probes = ((["mcp", "list"], "No MCP servers configured."),
                  (["plugin", "list"], "No plugins installed."),
                  (["agents"], ""))

        def run_probe(args, expected):
            probe = subprocess.run([str(exe), *args], cwd=cwd, env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
            if probe.returncode or (probe.stdout + probe.stderr).strip() != expected:
                raise AgentError("agent_inventory_not_accepted", started=False)

        with ThreadPoolExecutor(max_workers=len(probes)) as pool:
            futures = [pool.submit(run_probe, args, expected) for args, expected in probes]
            for fut in as_completed(futures):
                fut.result()
        if fingerprint is not None:
            with _INVENTORY_LOCK:
                if len(_INVENTORY_CACHE) >= 32:
                    _INVENTORY_CACHE.clear()
                _INVENTORY_CACHE[fingerprint] = time.monotonic() + INVENTORY_CACHE_TTL_SECONDS
        return False
    except AgentError:
        raise
    except (OSError, KeyError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise AgentError("agent_inventory_unavailable", started=False) from exc


def configure_tool_gate(root,scope):
    """One deterministic pre-tool gate for both sealed and research lanes."""
    root=Path(root)
    d=root/".agents"
    d.mkdir(exist_ok=True)
    scope_path=root/"scope.json"
    budget=root/"budget.txt"
    script=Path(__file__).with_name("antigravity_public_tool.py").resolve()
    scope_path.write_text(json.dumps(scope),encoding="utf-8")
    (d/"hooks.json").write_text(json.dumps({"crm-pre-tool-gate":{"PreToolUse":[{
        "matcher":"*","hooks":[{"type":"command",
        "command":shlex.join([sys.executable,"-B",str(script),"gate",str(scope_path),str(budget)]),
        "timeout":15}]}]}}))
    return scope_path,budget


def verify_init(event,cwd,model,*,optional_tools=()):
    """Validate the initial tool manifest before sending the user input."""
    if not isinstance(event,dict) or event.get("event")!="init":
        raise AgentError("agent_init_missing",started=False)
    meta=event.get("init")
    if not isinstance(meta,dict) or meta.get("model")!=model or meta.get("permission_mode")!="request-review":
        raise AgentError("agent_init_policy_mismatch",started=False)
    if not isinstance(meta.get("cwd"),str) or Path(meta["cwd"]).resolve()!=Path(cwd).resolve():
        raise AgentError("agent_init_workspace_mismatch",started=False)
    tools=meta.get("tools")
    if not isinstance(tools,list) or any(not isinstance(x,str) for x in tools):
        raise AgentError("agent_tool_inventory_invalid",started=False)
    names=set(tools)
    # Built-in tool names and counts can change without a CRM release.
    # Only reject unexpected external MCP entries here; this is not a
    # general tool allowlist or proof of runtime isolation.
    if len(names)!=len(tools) or any(x.startswith("mcp_") and x not in optional_tools for x in names):
        raise AgentError("agent_tool_inventory_changed",started=False)


def await_init(proc, output, cwd, model, *, optional_tools=(), timeout_seconds=INIT_TIMEOUT_SECONDS, errors=None):
    """Peek at the file without changing the shared child write offset."""
    timeout = max(5.0, float(timeout_seconds))
    deadline = time.monotonic() + timeout
    last_raw = b""
    exited_rc = None
    try:
        while time.monotonic() < deadline:
            raw = os.pread(output.fileno(), 65537, 0)
            last_raw = raw
            if b"\n" in raw:
                first = raw.split(b"\n", 1)[0]
                verify_init(strict_json(first.decode("utf-8")), cwd, model, optional_tools=optional_tools)
                rc = proc.poll()
                if rc is not None:
                    err_snip = _stderr_snippet(errors)
                    detail = f"rc={rc}" + (f" stderr={err_snip}" if err_snip else "")
                    raise AgentError("agent_exit_before_assignment", started=False, detail=detail)
                return
            rc = proc.poll()
            if len(raw) > 65536 or rc is not None:
                exited_rc = rc
                break
            time.sleep(.05)
        err_snip = _stderr_snippet(errors)
        out_snip = " ".join(last_raw[:200].decode("utf-8", errors="replace").split())
        parts = []
        if exited_rc is not None:
            parts.append(f"exited_early rc={exited_rc}")
        elif len(last_raw) > 65536:
            parts.append("init_line_oversize")
        else:
            parts.append(f"timeout_after={round(timeout, 1)}s")
        if err_snip:
            parts.append(f"stderr={err_snip}")
        if out_snip:
            parts.append(f"stdout={out_snip[:120]}")
        raise AgentError("agent_init_unavailable", started=False, detail=" ".join(parts))
    except (ProtocolError, ValueError, TypeError, OSError, UnicodeError) as exc:
        err_snip = _stderr_snippet(errors)
        out_snip = " ".join(last_raw[:160].decode("utf-8", errors="replace").split())
        detail = f"{type(exc).__name__}: {str(exc)[:120]}"
        if out_snip:
            detail += f" stdout={out_snip[:100]}"
        if err_snip:
            detail += f" stderr={err_snip[:140]}"
        raise AgentError("agent_init_invalid", started=False, detail=detail) from exc


def stop_process(proc):
    try:os.killpg(proc.pid,signal.SIGKILL)
    except ProcessLookupError:pass
    proc.wait()


def structured_failure(stderr,exit_code):
    """Classify only the CLI's structured nonzero failure, never model text.

    RESOURCE_EXHAUSTED may be capacity or rate limit, not necessarily an
    exhausted subscription. The request remains uncertain; no replay.
    """
    if exit_code!=3 or not isinstance(stderr,str) or len(stderr.encode("utf-8"))>MAX_ERROR_BYTES:
        return None
    rows=[line[len("AGY_ERROR:"):].strip() for line in stderr.splitlines() if line.startswith("AGY_ERROR:")]
    if len(rows)!=1:return None
    try:
        row=strict_json(rows[0])
    except (ProtocolError,ValueError,TypeError,RecursionError):
        return None
    if not isinstance(row,dict):return None
    status=row.get("status")
    if status=="RESOURCE_EXHAUSTED":
        return "agent_upstream_resource_exhausted"
    if status=="UNAUTHENTICATED":
        return "agent_authentication_required"
    if status=="PERMISSION_DENIED":
        return "agent_permission_denied"
    return None


def inspect_stderr(stream,exit_code):
    stream.seek(0,os.SEEK_END)
    if stream.tell()>MAX_ERROR_BYTES:return None
    stream.seek(0)
    try:return structured_failure(stream.read().decode("utf-8",errors="strict"),exit_code)
    except UnicodeError:return None


def _strip_extra_properties(value, schema):
    """Recursively drop unknown object keys when schema sets additionalProperties=False."""
    if not isinstance(schema, dict):
        return value
    if schema.get("type") == "object" and isinstance(value, dict):
        props = schema.get("properties") or {}
        cleaned = {}
        for k, v in value.items():
            if k in props:
                cleaned[k] = _strip_extra_properties(v, props[k])
            elif schema.get("additionalProperties") is not False:
                cleaned[k] = v
        return cleaned
    if schema.get("type") == "array" and isinstance(value, list):
        item_schema = schema.get("items") or {}
        return [_strip_extra_properties(v, item_schema) for v in value]
    return value


def _normalize_usage(raw):
    if not isinstance(raw, dict):
        return {k: 0 for k in USAGE}
    return {k: (raw[k] if type(raw.get(k)) is int and raw[k] >= 0 else 0) for k in USAGE}


def _normalize_duration(raw):
    if type(raw) in (int, float) and math.isfinite(raw) and raw >= 0:
        return float(raw)
    return 0.0


def terminal_json(text):
    """Accept a single JSON object, optionally wrapped in Markdown fence or brief prose.

    A presentation-only wrapper or leading/trailing note must not invalidate
    a complete business result. Still reject fragments and invalid JSON.
    """
    if isinstance(text, str):
        stripped = text.strip()
        match = re.fullmatch(r"\x60{3}(?:json)?[ \t]*\r?\n(.*?)\r?\n\x60{3}", stripped, re.S | re.I)
        if match:
            return strict_json(match.group(1))
        try:
            return strict_json(stripped)
        except ProtocolError:
            pass
        fenced = re.findall(r"\x60{3}(?:json)?[ \t]*\r?\n(.*?)\r?\n\x60{3}", stripped, re.S | re.I)
        for block in reversed(fenced):
            try:
                parsed = strict_json(block)
                if isinstance(parsed, dict):
                    return parsed
            except ProtocolError:
                continue
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = strict_json(stripped[start:end + 1])
                if isinstance(parsed, dict):
                    return parsed
            except ProtocolError:
                pass
        return strict_json(stripped)
    return strict_json(text)


def parse_completed(stdout, exit_code, schema, model):
    """Require one terminal, locally schema-validated result, not partial text."""
    if len(stdout.encode("utf-8")) > MAX_BYTES:
        raise fail("agent_output_too_large")
    final = None
    init = None
    input_steps = set()
    try:
        for line in stdout.splitlines():
            if not line.strip():
                continue
            event = strict_json(line)
            if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                raise fail("agent_invalid_event")
            if final is not None:
                raise fail("agent_event_after_result")
            if event["event"] == "init":
                if init is not None or input_steps:
                    raise fail("agent_duplicate_init")
                init = event
                if not isinstance(init.get("init"), dict) or init["init"].get("model") != model:
                    raise fail("agent_model_mismatch")
                if init["init"].get("permission_mode") != "request-review":
                    raise fail("agent_permission_mode_mismatch")
            elif event["event"] == "step_update":
                step = event.get("step_update")
                if not init or not isinstance(step, dict) or step.get("conversation_id") != init.get("conversation_id"):
                    raise fail("agent_invalid_step")
                if step.get("step_type") == "user_input":
                    input_steps.add(step.get("step_index"))
                if step.get("step_type") == "tool" or step.get("tool_name") or step.get("tool_info") or step.get("subagent_info"):
                    raise fail("agent_unexpected_tool_activity")
            elif event["event"] == "result":
                final = event.get("result")
                if not isinstance(final, dict):
                    raise fail("agent_invalid_terminal")
            else:
                raise fail("agent_unknown_event")
        if final and final.get("finished_reason") == "print_timeout":
            raise fail("agent_timeout")
        if exit_code:
            reason = final.get("finished_reason") if final else None
            raise fail("agent_timeout" if reason == "print_timeout" else "agent_nonzero",
                       detail=f"exit_code={exit_code} finished_reason={reason!r}")
        num_turns = final.get("num_turns") if final else None
        if not final or final.get("status") != "SUCCESS" or (num_turns is not None and (type(num_turns) is not int or num_turns < 1)):
            raise fail("agent_incomplete",
                       detail=f"status={final.get('status') if final else None!r} finished_reason={final.get('finished_reason') if final else None!r} num_turns={num_turns!r}")
        if not init or len(input_steps) < 1 or final.get("conversation_id") != init.get("conversation_id"):
            raise fail("agent_conversation_mismatch")
        if final.get("error") or final.get("finished_reason") not in (None, "", "stop", "completed", "end_turn"):
            raise fail("agent_incomplete",
                       detail=f"finished_reason={final.get('finished_reason')!r} error={str(final.get('error') or '')[:120]!r}")
        result = terminal_json(final.get("response"))
        if not isinstance(result, dict):
            raise fail("agent_missing_structured_output")
        result = _strip_extra_properties(result, schema)
        validate_value(result, schema)
        if (final.get("structured_output") is not None and final["structured_output"] != result
                or final.get("json_schema") is not None and final["json_schema"] != schema):
            raise fail("agent_result_mismatch")
        cid = final.get("conversation_id")
        if not isinstance(cid, str) or not cid or len(cid) > 128:
            raise fail("agent_missing_conversation_id")
        usage = _normalize_usage(final.get("usage"))
        duration = _normalize_duration(final.get("duration_seconds"))
    except (ProtocolError, UnicodeError, RecursionError) as exc:
        raise fail("agent_invalid_protocol", detail=f"{type(exc).__name__}: {str(exc)[:180]}") from None
    return AgentResult(result, cid, usage, duration, model)


def run_assignment(task, assignment, schema, *, executable,
                   model="gemini-4-neon-high", timeout_seconds=120):
    """One named full Agent assignment, currently only for isolated tests.

    The trusted caller supplies complete task policy and context. No raw
    inference endpoint, arbitrary tools, conversation reuse, or API key.
    """
    if task not in TASKS or model not in MODELS:
        raise AgentError("agent_task_or_model_not_allowed", started=False)
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 900:
        raise AgentError("agent_invalid_timeout", started=False)
    if not isinstance(assignment, str) or not assignment.strip():
        raise AgentError("agent_invalid_assignment", started=False)
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise AgentError("agent_invalid_schema", started=False)
    try:
        schema_bytes = json.dumps(schema, ensure_ascii=False, allow_nan=False).encode()
        payload = (json.dumps({"event":"user","message":{"content":
            "Complete this CRM assignment independently. Return the requested structured result. "
            "Do not approve, send, schedule, modify records or use unauthorized tools. Task: "
            + task + "\n" + assignment
            + "\nReturn exactly one JSON object, no markdown or extra text. Schema: "
            + schema_bytes.decode("utf-8")}}, ensure_ascii=False, allow_nan=False) + "\n").encode()
    except (TypeError, ValueError, UnicodeError):
        raise AgentError("agent_invalid_input", started=False) from None
    if len(payload) > 2 * 1024 * 1024:
        raise AgentError("agent_input_too_large", started=False)
    exe = Path(executable)
    if not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK):
        raise AgentError("agent_executable_unavailable", started=False)
    # Official cached login only. Do not inherit CRM secrets or API keys.
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    agy_home = resolve_agy_home()
    if agy_home:
        env["HOME"] = agy_home
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    timings = {}
    with tempfile.TemporaryDirectory(prefix="lanjing-neon-agent-") as td:
        t0 = time.monotonic()
        try:
            cache_hit = bool(verify_inventory(exe, td, env))
        except AgentError as exc:
            timings["inventory_verify_ms"] = round((time.monotonic() - t0) * 1000, 2)
            exc.stage_timings_ms = dict(timings)
            raise
        timings["inventory_verify_ms"] = round((time.monotonic() - t0) * 1000, 2)
        timings["inventory_cache_hit"] = cache_hit
        configure_tool_gate(td, {"allowed_hosts": [], "search_queries": [], "max_searches": 0, "max_reads": 0})
        args = [str(exe), "--input-format", "stream-json", "--output-format", "stream-json",
                "--model", model,
                "--sandbox", "--disable-slash-commands", "--settings",
                json.dumps(session_settings()),
                "--print-timeout", f"{timeout_seconds}s"]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            t_spawn = time.monotonic()
            try:
                proc = subprocess.Popen(args, cwd=td, env=env, stdin=subprocess.PIPE,
                    stdout=output, stderr=errors, start_new_session=True)
            except OSError:
                raise AgentError("agent_start_failed", started=False, stage_timings_ms=dict(timings)) from None
            try:
                await_init(proc, output, td, model, errors=errors)
            except AgentError as exc:
                timings["cli_init_ms"] = round((time.monotonic() - t_spawn) * 1000, 2)
                exc.stage_timings_ms = dict(timings)
                stop_process(proc)
                if proc.stdin:
                    proc.stdin.close()
                raise
            timings["cli_init_ms"] = round((time.monotonic() - t_spawn) * 1000, 2)
            t_comm = time.monotonic()
            try:
                proc.communicate(payload, timeout=timeout_seconds + 5)
            except (subprocess.TimeoutExpired, OSError) as exc:
                timings["communicate_ms"] = round((time.monotonic() - t_comm) * 1000, 2)
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise fail("agent_process_timeout" if isinstance(exc, subprocess.TimeoutExpired)
                           else "agent_process_io", stage_timings_ms=dict(timings)) from None
            timings["communicate_ms"] = round((time.monotonic() - t_comm) * 1000, 2)
            failure = inspect_stderr(errors, proc.returncode)
            if failure:
                raise fail(failure, stage_timings_ms=dict(timings))
            output.seek(0, os.SEEK_END)
            if output.tell() > MAX_BYTES:
                raise fail("agent_output_too_large", stage_timings_ms=dict(timings))
            output.seek(0)
            try:
                stdout = output.read().decode("utf-8", errors="strict")
            except UnicodeError:
                raise fail("agent_invalid_encoding", stage_timings_ms=dict(timings)) from None
            stderr_snip = _stderr_snippet(errors)
        t_parse = time.monotonic()
        try:
            parsed = parse_completed(stdout, proc.returncode, schema, model)
        except AgentError as exc:
            timings["parse_ms"] = round((time.monotonic() - t_parse) * 1000, 2)
            exc.stage_timings_ms = dict(timings)
            if stderr_snip:
                exc.detail = f"{exc.detail} stderr={stderr_snip}" if exc.detail else f"stderr={stderr_snip}"
            raise
        timings["parse_ms"] = round((time.monotonic() - t_parse) * 1000, 2)
        return AgentResult(parsed.result, parsed.conversation_id, parsed.usage,
                           parsed.duration_seconds, parsed.model, stage_timings_ms=dict(timings))
