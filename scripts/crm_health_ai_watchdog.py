#!/usr/bin/env python3
"""Host-level Health Watchdog & AI Self-Healing Dispatcher for Lanjing & Ouyuan CRMs.

Runs every 5 minutes via launchd (`com.chemresearch.crm.ai-watchdog`).
- Zero LLM cost when both CRMs are healthy.
- Detects service down, orchestrator thread_down/stale, >=3 consecutive failed
  orchestrator runs, unresolved poison-pill bounce alerts, or broken Gemini Decision API.
- On outage:
  1) Fires a macOS desktop notification immediately so the owner is alerted.
  2) Wakes an Antigravity AI engineer session (`agentapi new-conversation`) with exact
     diagnostic JSON and strict safety boundaries (never auto-approve/send/bypass DNC).
  3) Enforces per-fingerprint 60-minute cooldown and max 4 AI auto-repair wakes/day
     to prevent alert storms.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

LANJING_HEALTH_URL = os.environ.get("CRM_WATCHDOG_LANJING_URL", "http://127.0.0.1:4180/api/health")
OUYUAN_DIAG_CMD = [
    "/usr/bin/sudo",
    "-n",
    "/private/var/db/exportcrm/bin/ouyuan-apply-update",
    "diagnose",
]
AGENTAPI_BIN = Path(os.environ.get("CRM_WATCHDOG_AGENTAPI_BIN", str(Path.home() / ".gemini/antigravity/bin/agentapi")))
AGY_BIN = Path(os.environ.get("CRM_WATCHDOG_AGY_BIN", str(Path.home() / ".local/bin/agy")))
AI_MODEL = os.environ.get("CRM_WATCHDOG_AI_MODEL", "gemini-4-neon-high")
REPORTS_DIR = Path(
    os.environ.get(
        "CRM_WATCHDOG_REPORTS_DIR",
        "/Users/liyuekun/chem_research/customer-crm/runtime/ai_watchdog_reports",
    )
)
STATE_PATH = Path(
    os.environ.get(
        "CRM_WATCHDOG_STATE_PATH",
        "/Users/liyuekun/chem_research/customer-crm/runtime/crm_ai_watchdog_state.json",
    )
)
COOLDOWN_SECONDS = max(300, int(os.environ.get("CRM_WATCHDOG_COOLDOWN_SECONDS", "3600")))
MAX_DAILY_AI_WAKES = max(1, min(12, int(os.environ.get("CRM_WATCHDOG_MAX_DAILY_WAKES", "4"))))
CONSECUTIVE_FAIL_THRESHOLD = max(2, int(os.environ.get("CRM_WATCHDOG_FAIL_THRESHOLD", "3")))


def _now_bj_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _today_bj() -> str:
    return time.strftime("%Y-%m-%d")


def _load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"daily_wakes": {}, "fingerprints": {}, "active_incidents": {}, "last_check": None}


def _save_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def fetch_lanjing_health(timeout: float = 8.0, *, retry_delay: float = 10.0) -> dict[str, Any]:
    last_err = "unreachable"
    for attempt in range(2):
        try:
            req = urllib.request.Request(LANJING_HEALTH_URL, method="GET")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    return {"reachable": True, "payload": payload}
                last_err = f"HTTP {resp.status}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:180]}"
        if attempt == 0 and retry_delay > 0:
            time.sleep(retry_delay)
    return {"reachable": False, "error": last_err}


def fetch_ouyuan_diagnose(timeout: float = 15.0, *, retry_delay: float = 10.0) -> dict[str, Any]:
    last_err = "unreachable"
    for attempt in range(2):
        try:
            proc = subprocess.run(OUYUAN_DIAG_CMD, capture_output=True, text=True, timeout=timeout, check=False)
            if proc.returncode != 0:
                last_err = f"rc={proc.returncode} {(proc.stderr or proc.stdout).strip()[:180]}"
            else:
                parsed = json.loads(proc.stdout)
                diag = parsed.get("diagnose")
                if parsed.get("ok") and parsed.get("loaded") and isinstance(diag, dict) and not diag.get("error"):
                    return {"reachable": True, "payload": diag, "crm_log_tail": (parsed.get("crm_log_tail") or [])[-25:]}
                last_err = str((diag or {}).get("error") or f"loaded={parsed.get('loaded')} ok={parsed.get('ok')}")
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:180]}"
        if attempt == 0 and retry_delay > 0:
            time.sleep(retry_delay)
    return {"reachable": False, "error": last_err}


def evaluate_system(system_name: str, probe: dict[str, Any]) -> dict[str, Any]:
    """Evaluate one CRM probe into a structured incident report (empty issues == healthy)."""
    issues: list[dict[str, Any]] = []
    if not probe.get("reachable"):
        issues.append({
            "code": "service_unreachable",
            "severity": "critical",
            "detail": str(probe.get("error") or "unreachable"),
        })
        return _finalize_eval(system_name, issues, probe)

    p = probe.get("payload") or {}
    rc = p.get("runtime_control") if isinstance(p.get("runtime_control"), dict) else {}
    automation_enabled = bool(rc.get("automation_enabled", True))

    if automation_enabled:
        sup = p.get("orchestrator_supervisor") if isinstance(p.get("orchestrator_supervisor"), dict) else {}
        sup_health = str(sup.get("health") or "")
        if sup_health in {"thread_down", "stale", "consecutive_failures"}:
            issues.append({
                "code": f"orchestrator_{sup_health}",
                "severity": "critical",
                "detail": str(sup.get("last_error") or sup.get("last_action") or sup_health),
            })

        orc_live = p.get("orchestrator_live") if isinstance(p.get("orchestrator_live"), dict) else {}
        if orc_live and orc_live.get("background_enabled") and not orc_live.get("thread_alive"):
            issues.append({
                "code": "orchestrator_thread_dead",
                "severity": "critical",
                "detail": "orchestrator background thread_alive=False",
            })

        runs = p.get("orchestrator_runs") if isinstance(p.get("orchestrator_runs"), list) else []
        consec_fail = 0
        for r in runs:
            if isinstance(r, dict) and r.get("status") == "failed":
                consec_fail += 1
            else:
                break
        if consec_fail >= CONSECUTIVE_FAIL_THRESHOLD:
            top = runs[0] if runs else {}
            failed_steps = p.get("failed_steps") if isinstance(p.get("failed_steps"), list) else []
            step_err = ""
            if failed_steps and isinstance(failed_steps[0], dict):
                step_err = str(failed_steps[0].get("result_json") or failed_steps[0].get("error") or "")[:240]
            issues.append({
                "code": "orchestrator_consecutive_failures",
                "severity": "critical",
                "stopped_after": top.get("stopped_after"),
                "consecutive_failures": consec_fail,
                "detail": f"{top.get('id')} stopped_after={top.get('stopped_after')} err={top.get('error')} step={step_err}",
            })

        alerts = p.get("unresolved_critical_alerts") if isinstance(p.get("unresolved_critical_alerts"), list) else []
        for al in alerts:
            if isinstance(al, dict) and al.get("kind") == "email_bounce_poison_pill":
                issues.append({
                    "code": "email_bounce_poison_pill",
                    "severity": "high",
                    "detail": f"{al.get('title')}: {str(al.get('body') or '')[:200]}",
                })

    gdec = p.get("gemini_decision") if isinstance(p.get("gemini_decision"), dict) else {}
    if gdec.get("enabled") and int(gdec.get("calls") or 0) >= 5 and int(gdec.get("ok") or 0) == 0 and int(gdec.get("errors") or 0) >= 5:
        issues.append({
            "code": "gemini_decision_all_errors",
            "severity": "high",
            "detail": f"calls={gdec.get('calls')} errors={gdec.get('errors')} last_error={gdec.get('last_error')}",
        })

    return _finalize_eval(system_name, issues, probe)


def _finalize_eval(system_name: str, issues: list[dict[str, Any]], probe: dict[str, Any]) -> dict[str, Any]:
    if not issues:
        return {"system": system_name, "healthy": True, "issues": [], "fingerprint": None}
    sig_parts = [system_name] + sorted(
        f"{x.get('code')}:{x.get('stopped_after') or ''}:{str(x.get('detail') or '')[:80]}"
        for x in issues
    )
    fp = hashlib.sha256("|".join(sig_parts).encode("utf-8")).hexdigest()[:16]
    return {
        "system": system_name,
        "healthy": False,
        "issues": issues,
        "fingerprint": fp,
        "crm_log_tail": (probe.get("crm_log_tail") or [])[-15:],
    }


def _macos_notify(title: str, message: str) -> None:
    try:
        t = title.replace("\\", "\\\\").replace('"', '\\"')[:120]
        m = message.replace("\\", "\\\\").replace('"', '\\"')[:240]
        subprocess.run(
            ["/usr/bin/osascript", "-e", f'display notification "{m}" with title "{t}"'],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def build_ai_repair_prompt(report: dict[str, Any]) -> str:
    sys_name = report["system"]
    repo_dir = (
        "/Users/liyuekun/chem_research/customer-crm"
        if sys_name == "LANJING"
        else "/Users/liyuekun/chem_research/ouyuan/ouyuan-crm"
    )
    restart_cmd = (
        'launchctl kickstart -k "gui/$(id -u)/com.luoke.customercrm"'
        if sys_name == "LANJING"
        else "sudo -n /private/var/db/exportcrm/bin/ouyuan-apply-update sync"
    )
    verify_cmd = (
        "curl -s http://127.0.0.1:4180/api/health"
        if sys_name == "LANJING"
        else "sudo -n /private/var/db/exportcrm/bin/ouyuan-apply-update diagnose"
    )
    issues_json = json.dumps(report["issues"], ensure_ascii=False, indent=2)
    log_tail = "\n".join(report.get("crm_log_tail") or [])
    return (
        f"【CRM 自动告警自愈任务 · {sys_name}】\n"
        f"本机健康守卫（crm_health_ai_watchdog）于 {_now_bj_str()} 检测到 {sys_name} CRM 出现运行异常/停摆，请立即排查并安全修复：\n\n"
        f"1. 仓库路径：{repo_dir}\n"
        f"2. 告警详情：\n{issues_json}\n"
        + (f"\n3. 最近日志摘录：\n{log_tail}\n" if log_tail else "")
        + "\n硬性安全红线（严禁违反）：\n"
        "- 绝不自动批准、排程或发送任何 Email / WhatsApp；\n"
        "- 绝不绕过人工审批门禁、禁联规则、EU REACH 披露口径或 OS 隔离权限；\n"
        "- 绝不写入已冻结的 luoke_crm.db；\n"
        "- 严禁用裸 `except Exception: pass` 掩盖故障。\n\n"
        "标准修复闭环：\n"
        "1) 复现并定位精确根因（读取相关源码、日志、最近失败步骤）；\n"
        "2) 编写最小安全修复 + 针对该根因的回归单测并跑通；\n"
        f"3) 同步重启服务：`{restart_cmd}`；\n"
        f"4) 执行 `{verify_cmd}` 确认新一轮编排恢复正常、无持续报错；\n"
        "5) 仅提交本次修复相关的干净 commit，并用简体中文输出简明故障复盘与恢复证明。"
    )


def wake_ai_engineer(report: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    sys_name = report["system"]
    top_code = str((report["issues"][0] or {}).get("code") or "outage")
    title = f"[自动告警修复] {sys_name} {top_code}"
    prompt = build_ai_repair_prompt(report)
    if dry_run:
        return {"woken": False, "dry_run": True, "title": title, "prompt_chars": len(prompt)}
    # Path 1: Inside an Antigravity LS session (shows directly in Conversations UI)
    if os.environ.get("ANTIGRAVITY_LS_ADDRESS") and AGENTAPI_BIN.is_file():
        cmd = [
            str(AGENTAPI_BIN),
            "new-conversation",
            f"--model={AI_MODEL}",
            f"--title={title}",
            "--",
            prompt,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode == 0:
            return {
                "woken": True,
                "backend": "agentapi",
                "rc": 0,
                "stdout": (proc.stdout or "").strip()[:300],
                "title": title,
            }
    # Path 2: Standalone launchd mode via local `agy` CLI (detached with full incident log)
    if not AGY_BIN.is_file():
        return {"woken": False, "error": f"agy_missing:{AGY_BIN}"}
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    ts_slug = time.strftime("%Y%m%d_%H%M%S")
    log_file = REPORTS_DIR / f"{ts_slug}_{sys_name.lower()}_{top_code}.log"
    cmd = [
        str(AGY_BIN),
        "--mode",
        "auto",
        "--model",
        AI_MODEL,
        "--print-timeout",
        "600s",
        "--add-dir",
        "/Users/liyuekun/chem_research",
        "--print",
        prompt,
    ]
    env = dict(os.environ)
    env.setdefault("HOME", str(Path.home()))
    with log_file.open("wb") as lf:
        lf.write(f"=== {title} ({_now_bj_str()}) ===\n".encode("utf-8"))
        lf.flush()
        proc = subprocess.Popen(
            cmd,
            cwd="/Users/liyuekun/chem_research",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return {
        "woken": True,
        "backend": "agy_cli",
        "pid": proc.pid,
        "log_file": str(log_file),
        "title": title,
    }


def run_watchdog(
    *,
    check_only: bool = False,
    dry_run: bool = False,
    state_path: Path = STATE_PATH,
    lanjing_probe: dict[str, Any] | None = None,
    ouyuan_probe: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    now_ts = time.time() if now_ts is None else float(now_ts)
    today = _today_bj()
    state = _load_state(state_path)
    state.setdefault("daily_wakes", {})
    state.setdefault("fingerprints", {})
    state.setdefault("active_incidents", {})

    probes = {
        "LANJING": lanjing_probe if lanjing_probe is not None else fetch_lanjing_health(),
        "OUYUAN": ouyuan_probe if ouyuan_probe is not None else fetch_ouyuan_diagnose(),
    }
    reports = {name: evaluate_system(name, pr) for name, pr in probes.items()}
    actions: list[dict[str, Any]] = []

    for name, rep in reports.items():
        if rep["healthy"]:
            if name in state["active_incidents"]:
                prev = state["active_incidents"].pop(name)
                if not check_only and not dry_run:
                    _macos_notify(f"{name} CRM 已恢复正常", f"先前告警已解除：{prev.get('summary', '')}")
                actions.append({"system": name, "action": "resolved"})
            continue

        fp = str(rep["fingerprint"])
        summary = ", ".join(str(x.get("code")) for x in rep["issues"])
        state["active_incidents"][name] = {
            "fingerprint": fp,
            "summary": summary,
            "seen_at": _now_bj_str(),
        }
        if check_only:
            actions.append({"system": name, "action": "check_only_incident", "fingerprint": fp, "summary": summary})
            continue

        last_fp_ts = float((state["fingerprints"].get(fp) or {}).get("woken_at_ts") or 0.0)
        today_count = int(state["daily_wakes"].get(today) or 0)
        if last_fp_ts > 0 and (now_ts - last_fp_ts) < COOLDOWN_SECONDS:
            actions.append({"system": name, "action": "cooldown_suppressed", "fingerprint": fp, "summary": summary})
            continue
        if today_count >= MAX_DAILY_AI_WAKES:
            if not dry_run:
                _macos_notify(f"{name} CRM 异常（已达今日 AI 自愈上限）", summary)
            actions.append({"system": name, "action": "daily_cap_reached", "fingerprint": fp, "summary": summary})
            continue

        if not dry_run:
            _macos_notify(f"{name} CRM 停摆告警 · 已唤醒 AI 修复", summary)
        wake_res = wake_ai_engineer(rep, dry_run=dry_run)
        if wake_res.get("woken") or dry_run:
            state["fingerprints"][fp] = {"woken_at_ts": now_ts, "woken_at": _now_bj_str(), "system": name, "summary": summary}
            state["daily_wakes"][today] = today_count + 1
        actions.append({"system": name, "action": "ai_woken" if wake_res.get("woken") else "wake_result", "fingerprint": fp, "summary": summary, "wake": wake_res})

    # Keep only last 7 days in daily_wakes & prune old fingerprints > 7d
    for d_key in list(state["daily_wakes"].keys()):
        if d_key < today and len(state["daily_wakes"]) > 7:
            state["daily_wakes"].pop(d_key, None)
    for f_key, f_val in list(state["fingerprints"].items()):
        if now_ts - float((f_val or {}).get("woken_at_ts") or 0.0) > 7 * 86400:
            state["fingerprints"].pop(f_key, None)

    state["last_check"] = _now_bj_str()
    if not check_only:
        _save_state(state, state_path)

    return {
        "ok": all(r["healthy"] for r in reports.values()),
        "checked_at": state["last_check"],
        "reports": {k: {"healthy": v["healthy"], "issues": v["issues"], "fingerprint": v["fingerprint"]} for k, v in reports.items()},
        "actions": actions,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="CRM Health & AI Self-Healing Watchdog")
    ap.add_argument("--check-only", action="store_true", help="Inspect health only; never notify or wake AI")
    ap.add_argument("--dry-run", action="store_true", help="Evaluate cooldown/wake logic without calling agentapi")
    args = ap.parse_args()
    res = run_watchdog(check_only=args.check_only, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
