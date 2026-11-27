"""M762 isolated multi-process ledger contention and split-journal recovery."""
from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from multi_sales_m753_durable_intent_ledger import Ledger
from multi_sales_m760_synthetic_phase_evidence import PhaseJournal,PhaseDenied
ID="m762-intent@example.test"
ACC="alex@example.test"
MID="<m762-message@example.test>"
HASH="c"*64
KEY=b"2"*32

def worker_reserve_begin(path):
    ledger=Ledger(path)
    ledger.reserve(ID,HASH)
    return ledger.begin_smtp(ID)

def worker_recover(path):
    ledger=Ledger(path)
    return ledger.recover()

def contention(path,workers=4):
    # Separate OS processes, SQLite BEGIN IMMEDIATE is the arbitration point.
    with ProcessPoolExecutor(max_workers=workers) as pool:
        claimed=list(pool.map(worker_reserve_begin,[str(path)]*workers))
    ledger=Ledger(path)
    return {"workers":workers,"smtp_claims":sum(claimed),
            "attempts":ledger.state(ID)["attempt"],
            "can_send_production":False}

def split_order(ledger_path,phase_path,scenario):
    if scenario not in ("intent_first","phase_first","after_smtp_call","phase_tampered"):
        raise ValueError("Unsupported fictional split")
    ledger=Ledger(ledger_path)
    phase=PhaseJournal(phase_path,KEY)
    if scenario=="phase_first":
        phase.append(ID,ACC,MID,HASH,"reserved")
        ledger.reserve(ID,HASH)
    else:
        ledger.reserve(ID,HASH)
        phase.append(ID,ACC,MID,HASH,"reserved")
    ledger.begin_smtp(ID)
    if scenario in ("after_smtp_call","phase_tampered"):
        phase.append(ID,ACC,MID,HASH,"smtp_call_entered")
    if scenario=="phase_tampered":
        import sqlite3
        with sqlite3.connect(phase_path) as c:
            c.execute("UPDATE phase_events SET signature='invalid' WHERE sequence=2")
    ledger.recover()
    try:
        evidence=phase.verify(ID)
        verified=True
    except PhaseDenied:
        evidence=None
        verified=False
    return {"scenario":scenario,"state":ledger.state(ID)["state"],
            "phase_valid":verified,"last_phase":evidence["last_phase"] if evidence else None,
            "may_auto_retry":False,"manual_reconciliation_required":True}
