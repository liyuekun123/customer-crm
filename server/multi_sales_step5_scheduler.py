"""Single 4193 hub scheduler, explicit production cutover only.

Enumerate current unique mailbox owners, send at most one already-approved
due job per identity per tick using the original engine. No new drafts,
bulk replay, automatic retry of failed/unknown SMTP or queue provisioning.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import signal
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from pathlib import Path

import release_drain as DRAIN
import multi_sales_mail_hub_m658 as HUB
import multi_sales_step3_outbound as OUTBOUND
import smtp_channel_alert_service as SMTP_ALERT

# Python caches imported timezone policy modules. Restarting the 4180 CRM
# does NOT reload the independent, long-running 4193 sender. If a safety
# dependency changes on disk, do not CONSUME any one-use queue claims with
# the stale in-memory rules. The operator must reload 4193 first.
_POLICY_DEPENDENCIES=(
    Path(__file__).with_name('services.py'),
    Path(__file__).with_name('market_profile_policy.py'),
    Path(__file__).with_name('customer_timezone_inference.py'),
    Path(__file__).with_name('email_local_hours_policy.py'),
    Path(__file__).with_name('multi_sales_employee_smtp_worker.py'),
    Path(__file__).with_name('multi_sales_iris_dispatch_proof.py'),
    Path(__file__).with_name('sales_recipient_policy.py'),
    Path(__file__).with_name('email_country_policy_exception.py'),
    Path(__file__).with_name('lanjing_country_only_policy.py'),
    Path(__file__).with_name('qev_delivery_policy.py'),
    Path(__file__).with_name('temporary_delivery_policy.py'),
    Path(__file__).with_name('quickemailverification_service.py'),
    Path(__file__).with_name('lanjing_contact_priority.py'),
)
try:
    _POLICY_LOADED_STAT=tuple((p.stat().st_mtime_ns,p.stat().st_size)
                              for p in _POLICY_DEPENDENCIES)
except OSError:
    _POLICY_LOADED_STAT=None


def current_policy_stat():
    try:
        return tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in _POLICY_DEPENDENCIES)
    except OSError:
        return None


def runtime_policy_current()->bool:
    """Fail closed if any 4193 sending/timezone policy changed post-import."""
    if _POLICY_LOADED_STAT is None:
        return False
    cur = current_policy_stat()
    return cur is not None and cur == _POLICY_LOADED_STAT


def idle_for_reload(service: str = "hub", *, root: Path | None = None) -> bool:
    """True only when no maintenance hold exists and zero units hold the service flock."""
    if DRAIN.holding(service, root=root):
        return False
    _, lock_path = DRAIN.paths(service, root=root)
    fd = DRAIN.open_lock(lock_path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return not DRAIN.holding(service, root=root)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


class PolicyAutoReloader:
    """Gracefully exit a launchd-supervised 4193 hub once changed policy files settle & hub is idle.

    Prevents 4193 from staying permanently paused in HTTP 503 after code updates while
    keeping fail-closed semantics: no job is ever claimed under stale in-memory policy,
    and reload never interrupts an active HTTP/IMAP/SMTP unit or an operator release drain.
    """

    def __init__(
        self,
        *,
        debounce_ticks: int = 2,
        stat_fn=None,
        idle_fn=None,
        supervised_fn=None,
        signal_fn=None,
    ):
        self.debounce_ticks = max(2, int(debounce_ticks))
        self._stat_fn = stat_fn or current_policy_stat
        self._idle_fn = idle_fn or (lambda: idle_for_reload("hub"))
        self._supervised_fn = supervised_fn or (
            lambda: os.environ.get("CRM_TEST_MODE") != "1"
            and os.environ.get("LANJING_4193_AUTO_RELOAD_DISABLED") != "1"
            and os.getppid() == 1
        )
        self._signal_fn = signal_fn or (lambda: os.kill(os.getpid(), signal.SIGTERM))
        self._last_changed_stat = None
        self._stable_ticks = 0
        self.reloaded = False

    def observe_stale(self) -> str:
        if self.reloaded:
            return "already_reloading"
        if not self._supervised_fn():
            return "not_supervised"
        cur = self._stat_fn()
        if cur is None:
            self._last_changed_stat = None
            self._stable_ticks = 0
            return "stat_unavailable"
        if cur == self._last_changed_stat:
            self._stable_ticks += 1
        else:
            self._last_changed_stat = cur
            self._stable_ticks = 1
            return "debouncing"
        if self._stable_ticks < self.debounce_ticks:
            return "debouncing"
        if not self._idle_fn():
            return "busy_wait"
        self.reloaded = True
        self._signal_fn()
        return "reloading"

    def reset(self) -> None:
        self._last_changed_stat = None
        self._stable_ticks = 0


ENV='LANJING_4193_STEP5_SCHEDULER_ENABLED'


def commissioned():
    # Startup flags are never a sender lease: the real host must still have
    # both former KeepAlive launchd writers administratively disabled.
    from multi_sales_step5_writer_stop import old_services_remain_disabled
    return (os.environ.get('CRM_TEST_MODE')!='1'
            and os.environ.get(ENV)=='1'
            and os.environ.get('LANJING_UNIFIED_HUB_PORT')=='4193'
            and os.environ.get(OUTBOUND.CUTOVER)=='1'
            and os.environ.get(OUTBOUND.RELEASE)=='1'
            and old_services_remain_disabled())


def identities(database:Path,*,limit:int=16):
    if not 1<=limit<=16:raise ValueError('Account scheduler cap violated')
    with closing(SQLITE.read_only(Path(database), timeout=5)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        pairs=[(r[0],r[1]) for r in conn.execute('''
          SELECT DISTINCT b.user_id,a.id FROM channel_accounts a
          JOIN user_channel_bindings b ON b.account_id=a.id
          JOIN crm_users u ON u.id=b.user_id
          JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
          WHERE a.company_id='LANJING' AND a.channel='email'
            AND a.enabled=1 AND a.verification_status='verified'
            AND p.transport_key='http://127.0.0.1:4193'
            AND p.status='ready' AND b.permission='owner' AND b.active=1
            AND u.status='active' AND u.role IN ('admin','sales')
          ORDER BY a.id LIMIT ?''',(limit+1,))]
        if len(pairs)>limit:raise ValueError('Too many commissioned mailboxes')
        approved=[]
        for actor,account in pairs:
            try:
                exact=HUB._mailbox(conn,actor,account)
                if (exact['transport_key']=='http://127.0.0.1:4193'
                        and exact['enabled']==1):
                    approved.append((actor,account))
            except (HUB.MailHubRegistryError,HUB.MailHubAuthError):
                continue
        return approved


def one_tick(database:Path,runtime:Path,pool):
    if not commissioned():
        return {'ok':False,'status':'scheduler_not_commissioned',
                'claimed':0,'smtp_sent':0}
    if not runtime_policy_current():
        # No queue claim. An unconfirmed SMTP outcome must never be created
        # just because services.py has newer country/tz aliases.
        return {'ok':False,'status':'policy_reload_required',
                'claimed':0,'smtp_accepted':0,'smtp_sent':0}
    counts={'attempted_accounts':0,'claimed':0,'smtp_accepted':0,
            'held_or_uncommissioned':0,'smtp_channel_wait':0}
    for actor,account in identities(database):
        if DRAIN.holding("hub"):
            break
        counts['attempted_accounts']+=1
        try:
            # One durable physical claim per account; receipt and SMTP
            # proof are owned by the existing v2 queue and original engine.
            result=OUTBOUND.dispatch_due(database,runtime,pool,actor,account)
            if result.get('status')=='no_due_job' and SMTP_ALERT.needs_probe(runtime,account):
                # A prior outage remains monitored even without due mail.
                # AUTH/NOOP only, not a real customer message.
                if pool.smtp_ready(actor,account,enabled=True):
                    result_for_alert={'status':'smtp_channel_recovered'}
                else:
                    result_for_alert={'status':'smtp_channel_wait','circuit_open':pool.smtp_circuit_open(account)}
            else:
                result_for_alert=result
            SMTP_ALERT.observe(database,runtime,actor,account,result_for_alert)
            if result.get('status')=='smtp_channel_wait':
                counts['smtp_channel_wait']+=1
            elif result.get('status')!='no_due_job':
                counts['claimed']+=1
            if result.get('smtp_accepted'):
                counts['smtp_accepted']+=1
        except (OUTBOUND.Stage3OutboundDenied,ValueError,
                sqlite3.Error,OSError):
            counts['held_or_uncommissioned']+=1
        except Exception as exc:
            import database_access as DB_ACCESS
            if isinstance(exc, DB_ACCESS.DBError):
                counts['held_or_uncommissioned']+=1
            else:
                raise
    return {'ok':True,**counts,'unknown_never_retried':True}


async def run(database:Path,runtime:Path,pool,*,interval:float=30.0,policy_check_interval:float=2.0):
    import database_access as DB_ACCESS
    if not 10<=interval<=300:raise ValueError('Unsafe mailbox polling interval')
    check_step=max(0.5,min(float(policy_check_interval),float(interval)))
    reloader=PolicyAutoReloader(debounce_ticks=2)
    while True:
        if commissioned():
            try:
                outcome=await asyncio.to_thread(DRAIN.run,"hub",one_tick,database,runtime,pool)
                if isinstance(outcome,dict) and outcome.get('status')=='policy_reload_required':
                    state=await asyncio.to_thread(reloader.observe_stale)
                    if state=='reloading':
                        print('[4193] policy files changed and settled while idle; exiting cleanly for launchd reload')
                        return
                else:
                    reloader.reset()
            except (sqlite3.Error,DB_ACCESS.DBError,ValueError,OSError):
                pass  # no retry of a claimed message; next tick sees queue
        # Poll policy file mtime/size every ~2s during the idle interval so a
        # code update triggers graceful reload in ~4-6s instead of ~35s.
        slept=0.0
        while slept<interval:
            step=min(check_step,interval-slept)
            await asyncio.sleep(step)
            slept+=step
            if not commissioned():
                continue
            if not runtime_policy_current():
                state=await asyncio.to_thread(reloader.observe_stale)
                if state=='reloading':
                    print('[4193] policy files changed and settled while idle; exiting cleanly for launchd reload')
                    return
                if state in ('debouncing','busy_wait'):
                    # Stay in fast policy-watch cadence until settled & idle.
                    slept=max(0.0,interval-check_step)
            else:
                reloader.reset()


async def run_archive_recovery(database:Path,runtime:Path,*,interval:float=300.0):
    """A slow IMAP operation must never delay the separate SMTP scheduler."""
    import database_access as DB_ACCESS
    from email_sent_archive_recovery import run_pending
    if not 60<=interval<=600: raise ValueError('Unsafe archive polling interval')
    while True:
        if commissioned():
            try:
                await asyncio.to_thread(DRAIN.run,"hub",run_pending,database,runtime)
            except (sqlite3.Error,DB_ACCESS.DBError,ValueError,OSError):
                pass
        await asyncio.sleep(interval)
