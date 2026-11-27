from __future__ import annotations
import json
from db import get_conn, now_str
import prospect_plexconcil_provider as PLEX
from prospect_source_pilot import PILOT_SOURCE_RESULT_CAP

SOURCE_ID="SRC-IN-TRADE-PLEXCONCIL"

def activate(conn):
    row=conn.execute("SELECT * FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone()
    if not row:
        raise RuntimeError("PLEXCONCIL source missing")
    source=dict(row)
    report=PLEX.recover_source(source,identity_limit=PILOT_SOURCE_RESULT_CAP)
    if not report.get("pilot_ready") or int(report.get("buyer_ready_count") or 0)<1:
        raise RuntimeError("PLEXCONCIL Buyer/Application compatibility is not pilot-ready")
    notes=json.loads(source.get("notes") or "{}")
    now=now_str()
    notes["ds09_pilot"]={
        "phase":"DS-09-05",
        "enabled_at":now,
        "source_result_cap":PILOT_SOURCE_RESULT_CAP,
        "mode":"plexconcil_application_buyer_recovery",
        "buyer_ready_count":int(report.get("buyer_ready_count") or 0),
        "application_evidence_gate":True,
        "purchase_evidence_required_for_verified_purchase":True,
        "auto_first_touch":False,
        "threshold_override":False,
    }
    conn.execute(
        "UPDATE discovery_source_registry SET is_enabled=1,source_only=1,notes=?,updated_at=? WHERE id=?",
        (json.dumps(notes,ensure_ascii=False,sort_keys=True),now,SOURCE_ID),
    )
    conn.commit()
    return {
        "source_id":SOURCE_ID,
        "enabled":True,
        "buyer_ready_count":report.get("buyer_ready_count"),
        "auto_first_touch":False,
        "source_cap":PILOT_SOURCE_RESULT_CAP,
    }

if __name__=="__main__":
    conn=get_conn()
    try:
        print(json.dumps(activate(conn),ensure_ascii=False,sort_keys=True))
    finally:
        conn.close()
