#!/usr/bin/env python3
"""M727 isolated *one-shot* real-identity supervisor rehearsal.

Operates in THIS command's short-lived Python process, not inside the
long-running 4193 email sender. It uses the exact M726 supervisor and M725
workers to inspect the live Alex/Iris CRM account binding and physical
mailbox queue metadata through SQLite mode=ro.

No SMTP, IMAP, outbound sends, queue writes, email cancellation, job retry,
production schema change, Keychain lookup, employee identity mutation or
4192/4193 restart. --check is strictly preflight, --rehearse also starts
and then reaps its *own* audit-only subprocesses. A crash test is applied
only to a child created by this script, NEVER the 4192/4193 services.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_supervisor_m726 as SUP
import multi_sales_mail_hub_worker_m725 as WORKER

ACCOUNTS=tuple(WORKER.PRODUCTION)
CONFIRM="AUTHORIZE M727 READONLY WORKER REHEARSAL"


def _formal_preflight()->dict:
    db=WORKER.CRM
    if db.is_symlink() or not db.is_file():
        raise RuntimeError("CRM file unavailable")
    actors={}
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("CRM integrity unavailable")
        for account in ACCOUNTS:
            rows=c.execute(
                """SELECT b.user_id,c.address_normalized
                   FROM channel_accounts c
                   JOIN user_channel_bindings b ON b.account_id=c.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE c.id=? AND c.company_id='LANJING'
                     AND c.channel='email' AND b.permission='owner'
                     AND b.active=1 AND u.status='active'""",
                (account,)).fetchall()
            if len(rows)!=1:
                raise RuntimeError("Mailbox owner is not unique")
            actor=rows[0]["user_id"]
            sender=rows[0]["address_normalized"]
            if sender!=WORKER.PRODUCTION[account][0]:
                raise RuntimeError("Mailbox sender does not match registered worker")
            proof=HUB._mailbox(c,actor,account)
            if proof["transport_key"]!=f"http://127.0.0.1:{WORKER.PRODUCTION[account][1]}":
                raise RuntimeError("Physical mail transport endpoint changed")
            actors[account]=actor
    return actors


def _physical_preflight()->dict:
    outcome={}
    for address,(port,queue_path) in WORKER.OUTBOUND.PHYSICAL_QUEUES.items():
        path=Path(queue_path)
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Physical queue unavailable")
        with closing(sqlite3.connect(
                path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
            c.execute("PRAGMA query_only=ON")
            if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RuntimeError("Physical queue integrity unavailable")
            records=c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            nonterminal=c.execute(
                """SELECT COUNT(*) FROM outbox
                   WHERE status NOT IN ('sent','failed','cancelled')"""
            ).fetchone()[0]
        outcome[address]={
            "physical_port":port,
            "total_jobs":records,
            "in_flight_jobs":nonterminal,
        }
    return outcome


def _live_rehearsal(actors:dict)->dict:
    supervisor=SUP.AuditSupervisor()
    status={}
    try:
        pids=set()
        for account,actor in actors.items():
            state=supervisor.audit(actor,account)
            if (state["ok"] is not True
                    or state["can_send"] is not False
                    or state["credential_loaded"] is not False
                    or state["smtp_calls"]!=0 or state["imap_calls"]!=0
                    or state["queue_writes"]!=0
                    or state["physical_services_consolidated"] is not False):
                raise RuntimeError("Real-identity worker violated readonly proof")
            pids.add(state["worker_pid"])
            status[account]={
                "worker_pid":state["worker_pid"],
                "original_physical_port":state["current_physical_mail_port"],
                "legacy_queue_jobs":state["legacy_queue_jobs"],
                "legacy_in_flight":state["legacy_in_flight"],
                "history_exact_matches":state["history_exact_matches"],
                "future_private_queue":state["future_private_queue"],
                "blocker_count":state["migration_blocker_count"],
                "can_send":False,
            }
        if len(pids)!=len(ACCOUNTS):
            raise RuntimeError("Two accounts unexpectedly share one process")
        for account,actor in actors.items():
            second=supervisor.audit(actor,account)
            if second["worker_pid"]!=status[account]["worker_pid"]:
                raise RuntimeError("Unwanted duplicate process for same account")

        # A false owner claim may never evict the real owner's process.
        a,b=ACCOUNTS
        try:
            supervisor.audit(actors[b],a)
            raise RuntimeError("Cross-employee impersonation unexpectedly accepted")
        except (SUP.SupervisorGuardError,HUB.MailHubRegistryError):
            pass
        if supervisor.audit(actors[a],a)["worker_pid"]!=status[a]["worker_pid"]:
            raise RuntimeError("Cross-account probe evicted rightful worker")

        # Only kill the newly spawned, credential-free, read-only child
        # owned by THIS test process. Deliberately do not touch 4192/4193.
        child=supervisor.workers[a].proc
        if child.pid not in pids or child.poll() is not None:
            raise RuntimeError("Rehearsal child identity changed")
        child.kill()
        child.wait(timeout=4)
        try:
            supervisor.audit(actors[a],a)
            raise RuntimeError("Dead worker automatically restarted")
        except SUP.SupervisorGuardError:
            pass
        if (a not in supervisor.quarantined
                or a in supervisor.workers):
            raise RuntimeError("Crashed worker was not isolated")
        healthy=supervisor.audit(actors[b],b)
        if healthy["worker_pid"]!=status[b]["worker_pid"]:
            raise RuntimeError("Sibling mailbox impacted by isolated crash")
        if supervisor.close_idle(idle_seconds=0)!=1:
            raise RuntimeError("Last idle audit worker not reaped")
        if supervisor.workers:
            raise RuntimeError("Read-only worker cleanup incomplete")
        return {
            "ok":True,"rehearsed_real_accounts":len(ACCOUNTS),
            "distinct_os_processes":len(pids),
            "one_worker_crashed_intentionally":True,
            "crashed_worker_quarantined_without_restart":True,
            "other_mailbox_remained_healthy":True,
            "children_reaped":True,
            "physical_mail_services_restarted":False,
            "smtp_calls":0,"imap_calls":0,"production_queue_writes":0,
            "account_results":status,
        }
    finally:
        supervisor.close_all()


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--rehearse",action="store_true")
    parser.add_argument("--confirmation",default="")
    args=parser.parse_args()
    if args.rehearse and args.confirmation!=CONFIRM:
        raise RuntimeError("Explicit one-shot authorization phrase required")
    if not args.rehearse and args.confirmation:
        raise RuntimeError("Check-only mode does not take authorization phrase")
    actors=_formal_preflight()
    preflight=_physical_preflight()
    if args.rehearse:
        outcome=_live_rehearsal(actors)
        outcome["post_queue_state"]=_physical_preflight()
        outcome["post_formal_owner_preserved"]=(
            _formal_preflight()==actors)
        return outcome
    return {
        "ok":True,"mode":"preflight_only",
        "supervisor_child_spawned":False,
        "smtp_calls":0,"imap_calls":0,
        "account_queue_states":preflight,
        "distinct_authorized_mailboxes":len(actors),
    }


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
