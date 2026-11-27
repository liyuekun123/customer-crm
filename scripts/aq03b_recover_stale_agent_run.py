"""AQ-03B: explicitly close one orphaned run ledger; never replay business work.

Dry-run default. Only AWR-0009, with newer completed work, no active
orchestrator/discovery, no email sending, stale >= 6h, and matching original
payload. The interruption outcome is unknown: do NOT claim successful work.
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import services as SV
from db import now_str

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
LEGACY=(ROOT/"server/data/luoke_crm.db").resolve()
RUN_ID="AWR-0009"


def recover(path, *, apply=False, now=None):
    target=Path(path).resolve()
    qa=target.name=="lanjing_test.db" and target.parent.name.startswith("aq03ab_") and target.parent.parent==(ROOT/"backups").resolve()
    if target==LEGACY or not (target==LIVE or qa):
        raise ValueError("Only independent Lanjing live DB or AQ-03B test copy")
    con=sqlite3.connect(str(target),timeout=12)
    con.row_factory=sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        row=con.execute("SELECT * FROM agent_work_runs WHERE id=?",(RUN_ID,)).fetchone()
        if not row:raise ValueError("Run missing")
        original=dict(row)
        if original["status"]!="running" or original.get("finished_at") or original.get("result_json")!="{}":
            raise ValueError("Run no longer matches orphan baseline; refuse to overwrite")
        clock=now or dt.datetime.fromisoformat(now_str()[:19])
        started=dt.datetime.fromisoformat(str(original["started_at"])[:19])
        if (clock-started).total_seconds()<6*3600:
            raise ValueError("Run too recent; active worker may still be executing")
        newer=con.execute("SELECT COUNT(*) FROM agent_work_runs WHERE started_at>? AND status='completed' AND finished_at IS NOT NULL",(original["started_at"],)).fetchone()[0]
        if not newer:raise ValueError("No newer successful work; cannot declare orphan")
        running_discovery=con.execute("SELECT COUNT(*) FROM discovery_runs WHERE status='running'").fetchone()[0]
        sending=con.execute("SELECT COUNT(*) FROM email_outbox WHERE status IN ('sending','awaiting_confirmation')").fetchone()[0]
        if running_discovery or sending:raise ValueError("Active work: do not alter run ledger")
        orch=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worker_orchestrator_runs'").fetchone()
        if orch and con.execute("SELECT COUNT(*) FROM worker_orchestrator_runs WHERE status='running'").fetchone()[0]:
            raise ValueError("Orchestrator is running")
        counts={t:con.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("customers","tasks","email_outbox","whatsapp_outbox","prospect_candidates")}
        payload={
            "recovery":"aq03b_stale_run_orphaned",
            "reason":"Lost terminal status after process interruption; work outcome unknown",
            "replayed":False,"created_outbox":False,"manual_recovery_required":False,
            "original_status":"running","original_actor":original.get("actor"),
            "original_acquisition_run_id":original.get("acquisition_run_id"),
        }
        if apply:
            con.execute("UPDATE agent_work_runs SET status='interrupted', finished_at=?, result_json=? WHERE id=? AND status='running' AND finished_at IS NULL",
                        (clock.strftime("%Y-%m-%d %H:%M:%S"),json.dumps(payload,ensure_ascii=False),RUN_ID))
            updated=dict(con.execute("SELECT * FROM agent_work_runs WHERE id=?",(RUN_ID,)).fetchone())
            SV.log_changes(con,"agent_work_runs",RUN_ID,original,updated,
                reason="AQ-03B ledger repair; mark interrupted, never replay",actor="aq03b_recovery")
            assert {t:con.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in counts}==counts
            con.commit()
        else:con.rollback()
        return {"id":RUN_ID,"mode":"apply" if apply else "dry_run","new_status":"interrupted",
                "newer_completed_runs":newer,"outcome_unknown":True,"replayed":False,
                "counts_unmodified":True}
    except Exception:
        con.rollback();raise
    finally:con.close()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--database",default=str(LIVE))
    parser.add_argument("--apply",action="store_true")
    opt=parser.parse_args()
    print(json.dumps(recover(opt.database,apply=opt.apply),ensure_ascii=False))
