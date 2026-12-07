"""Self-recovery watchdog when 4180 CRM starts in Step5 read-only hold mode.

If 4180 booted before 4193 was ready (for example after a Mac reboot/wake or
transient 4193 reload), launchd_crm.sh keeps 4180 in read-only protection
(`LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED != 1`). Rather than leaving CRM
stuck in read-only mode forever after 4193 becomes healthy, this lightweight
watchdog periodically runs the official read-only `verify_step5_runtime_ready`
verifier; once 4193 is verified `'ready'` twice consecutively (and no operator
maintenance hold is active), it gracefully exits 4180 via SIGTERM so launchd
respawns 4180 through the full launchd_crm.sh verification gate.

Safety invariants:
- Never mutates env flags or grants write/send permissions in-memory.
- Never runs in tests or when CRM is not launchd-managed.
- Never runs when CRM is already in full Step5 cutover mode.
- Never sends emails or modifies CRM database state.
"""
from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

import release_drain as DRAIN

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
MARKER_PATH = ROOT / "runtime" / "step5_transition_hold.active"

_stop_event = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()


def is_readonly_hold_mode(*, marker_path: Path = MARKER_PATH) -> bool:
    """True only when launchd-managed 4180 is actively held in Step5 read-only mode."""
    if os.environ.get("CRM_TEST_MODE") == "1":
        return False
    if os.environ.get("CRM_STEP5_READONLY_RECOVERY_DISABLED") == "1":
        return False
    if os.environ.get("CRM_LAUNCHD_MANAGED") != "1":
        return False
    if not marker_path.exists():
        return False
    cutover = os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED") == "1"
    step4 = os.environ.get("LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED") == "1"
    return not (cutover and step4)


def _default_ready_check() -> str:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    import verify_step5_runtime_ready as VERIFY
    return str(VERIFY.status(root=ROOT) or "")


class ReadonlyRecoveryController:
    """Stateful 2-tick readiness check before triggering a clean launchd respawn."""

    def __init__(
        self,
        *,
        required_consecutive: int = 2,
        ready_fn=None,
        holding_fn=None,
        signal_fn=None,
    ):
        self.required_consecutive = max(2, int(required_consecutive))
        self._ready_fn = ready_fn or _default_ready_check
        self._holding_fn = holding_fn or (lambda: DRAIN.holding("crm") or DRAIN.holding("hub"))
        self._signal_fn = signal_fn or (lambda: os.kill(os.getpid(), signal.SIGTERM))
        self.consecutive_ready = 0
        self.triggered = False

    def poll_once(self) -> str:
        if self.triggered:
            return "already_triggered"
        if self._holding_fn():
            self.consecutive_ready = 0
            return "drain_hold"
        try:
            state = self._ready_fn()
        except Exception:
            self.consecutive_ready = 0
            return "check_error"
        if state != "ready":
            self.consecutive_ready = 0
            return "not_ready"
        self.consecutive_ready += 1
        if self.consecutive_ready < self.required_consecutive:
            return "confirming"
        self.triggered = True
        self._signal_fn()
        return "restarting"


def _loop(poll_seconds: float = 30.0) -> None:
    ctrl = ReadonlyRecoveryController(required_consecutive=2)
    while not _stop_event.wait(poll_seconds):
        outcome = ctrl.poll_once()
        if outcome == "restarting":
            print(
                "[step5-recovery] 4193 verified ready twice consecutively; "
                "exiting 4180 gracefully for launchd respawn out of read-only protection"
            )
            return


def start(*, poll_seconds: float = 30.0) -> bool:
    global _thread
    if not is_readonly_hold_mode():
        return False
    with _lock:
        if _thread is not None and _thread.is_alive():
            return True
        _stop_event.clear()
        _thread = threading.Thread(
            target=_loop,
            args=(max(5.0, float(poll_seconds)),),
            name="step5-readonly-recovery",
            daemon=True,
        )
        _thread.start()
        print("[step5-recovery] CRM started in 4193 read-only protection; auto-recovery watchdog active")
        return True


def stop() -> None:
    global _thread
    _stop_event.set()
    with _lock:
        _thread = None
