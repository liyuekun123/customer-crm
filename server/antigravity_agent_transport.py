"""Dormant native full-Agent transport; no production routing or API proxy."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import tempfile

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


class AgentError(RuntimeError):
    def __init__(self, code, *, started):
        super().__init__(code)
        self.code = code
        self.started = started
        self.fallback_safe = not started


@dataclass(frozen=True)
class AgentResult:
    result: dict
    conversation_id: str
    usage: dict
    duration_seconds: float
    model: str


def fail(code):
    return AgentError(code, started=True)


def session_settings(*,deny=DENY,allow=()):
    """Per-invocation subscription-only settings, never alter user settings."""
    return {"useG1Credits":False,"permissions":{"deny":list(deny),"allow":list(allow)}}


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
            raise fail("agent_timeout" if reason == "print_timeout" else "agent_nonzero")
        if not final or final.get("status") != "SUCCESS" or final.get("num_turns") != 1:
            raise fail("agent_incomplete")
        if not init or len(input_steps) != 1 or final.get("conversation_id") != init.get("conversation_id"):
            raise fail("agent_conversation_mismatch")
        if final.get("error") or final.get("finished_reason") not in (None, "", "stop", "completed"):
            raise fail("agent_incomplete")
        result = final.get("structured_output")
        if not isinstance(result, dict):
            raise fail("agent_missing_structured_output")
        validate_value(result, schema)
        if final.get("json_schema") != schema or strict_json(final.get("response")) != result:
            raise fail("agent_result_mismatch")
        cid, usage = final.get("conversation_id"), final.get("usage")
        if not isinstance(cid, str) or not cid or len(cid) > 128:
            raise fail("agent_missing_conversation_id")
        if not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0 for k in USAGE):
            raise fail("agent_invalid_usage")
        duration = final.get("duration_seconds")
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
            raise fail("agent_invalid_duration")
    except (ProtocolError, UnicodeError, RecursionError):
        raise fail("agent_invalid_protocol") from None
    return AgentResult(result, cid, {k: usage[k] for k in USAGE}, float(duration), model)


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
        payload = (json.dumps({"event":"user","message":{"content":
            "Complete this CRM assignment independently. Return the requested structured result. "
            "Do not approve, send, schedule, modify records or use unauthorized tools. Task: "
            + task + "\n" + assignment}}, ensure_ascii=False, allow_nan=False) + "\n").encode()
        schema_bytes = json.dumps(schema, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, UnicodeError):
        raise AgentError("agent_invalid_input", started=False) from None
    if len(payload) + len(schema_bytes) > 2 * 1024 * 1024:
        raise AgentError("agent_input_too_large", started=False)
    exe = Path(executable)
    if not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK):
        raise AgentError("agent_executable_unavailable", started=False)
    # Official cached login only. Do not inherit CRM secrets or API keys.
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    with tempfile.TemporaryDirectory(prefix="lanjing-neon-agent-") as td:
        schema_path = Path(td) / "schema.json"
        schema_path.write_bytes(schema_bytes)
        schema_path.chmod(0o600)
        args = [str(exe), "--input-format", "stream-json", "--output-format", "stream-json",
                "--model", model, "--json-schema", str(schema_path),
                "--sandbox", "--disable-slash-commands", "--settings",
                json.dumps(session_settings()),
                "--print-timeout", f"{timeout_seconds}s"]
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            try:
                proc = subprocess.Popen(args, cwd=td, env=env, stdin=subprocess.PIPE,
                    stdout=output, stderr=errors, start_new_session=True)
            except OSError:
                raise AgentError("agent_start_failed", started=False) from None
            try:
                proc.communicate(payload, timeout=timeout_seconds + 5)
            except (subprocess.TimeoutExpired, OSError) as exc:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise fail("agent_process_timeout" if isinstance(exc, subprocess.TimeoutExpired)
                           else "agent_process_io") from None
            failure=inspect_stderr(errors,proc.returncode)
            if failure:raise fail(failure)
            output.seek(0, os.SEEK_END)
            if output.tell() > MAX_BYTES:
                raise fail("agent_output_too_large")
            output.seek(0)
            try:
                stdout = output.read().decode("utf-8", errors="strict")
            except UnicodeError:
                raise fail("agent_invalid_encoding") from None
        return parse_completed(stdout, proc.returncode, schema, model)
