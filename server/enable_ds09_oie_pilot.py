"""DS-09-01: add Thailand OIE to the existing source pilot without disabling other sources."""
from __future__ import annotations
import json
from db import get_conn, now_str
from prospect_source_pilot import PILOT_SOURCE_RESULT_CAP

SOURCE_ID="SRC-TH-DIR-OIE-PACKAGING"

def activate(conn):
    row=conn.execute("SELECT * FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone()
    if not row: raise RuntimeError("OIE source missing")
    row=dict(row)
    notes=json.loads(row.get("notes") or "{}")
    if (notes.get("ds03a_compatibility") or {}).get("status")!="compatible":
        raise RuntimeError("OIE source is not compatibility-ready")
    now=now_str()
    notes["ds09_pilot"]={"phase":"DS-09-01","enabled_at":now,"source_result_cap":PILOT_SOURCE_RESULT_CAP,
        "mode":"direct_provider_prefilter_pool","auto_first_touch":False,"threshold_override":False}
    # collect_enabled_source_results currently recognizes ds04_pilot readiness.
    notes["ds04_pilot"]={"enabled_at":now,"source_result_cap":PILOT_SOURCE_RESULT_CAP,
        "mode":"direct_provider","auto_first_touch":False,"threshold_override":False}
    conn.execute("UPDATE discovery_source_registry SET is_enabled=1,source_only=1,notes=?,updated_at=? WHERE id=?",
        (json.dumps(notes,ensure_ascii=False,sort_keys=True),now,SOURCE_ID))
    conn.commit()
    return {"source_id":SOURCE_ID,"enabled":True,"auto_first_touch":False,"source_cap":PILOT_SOURCE_RESULT_CAP}

if __name__=="__main__":
    conn=get_conn()
    try: print(json.dumps(activate(conn),ensure_ascii=False,sort_keys=True))
    finally: conn.close()
