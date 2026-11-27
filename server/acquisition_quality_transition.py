"""SLO-09 quality transition ledger."""
from __future__ import annotations
import hashlib, json
STAGES=("buyer_icp","application_ready","development_ready")
PHASE="SLO-09"
VERSION="acquisition-quality-transition-ledger-v1"

def _table_exists(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prospect_quality_transitions'").fetchone())

def _event_id(candidate_id,stage,observed_at):
    return "AQT-"+hashlib.sha1((candidate_id+"|"+stage+"|"+observed_at).encode()).hexdigest()[:20]

def current_states(conn):
    import acquisition_supply_slo as SLO
    app_map,purchase_map=SLO._latest_signal_maps(conn)
    contacts=SLO._verified_contact_set(conn)
    products=SLO._specific_product_set(conn)
    out={x:set() for x in STAGES}
    for row in conn.execute("SELECT * FROM prospect_candidates"):
        c=dict(row); cid=str(c["id"])
        if not SLO._is_active_candidate(c): continue
        if str(c.get("buyer_fit") or "") in SLO.VALID_BUYER_FITS: out["buyer_icp"].add(cid)
        app=(app_map.get(cid) or {}).get("metadata") or {}
        purchase=(purchase_map.get(cid) or {}).get("metadata") or {}
        if SLO._application_ready(app): out["application_ready"].add(cid)
        if SLO._development_ready(c,app_meta=app,purchase_meta=purchase,verified_contacts=contacts,specific_products=products):
            out["development_ready"].add(cid)
    return out

def capture(conn,observed_at,source="supply_reconcile",baseline_existing=False):
    if not _table_exists(conn): return {"phase":PHASE,"available":False,"inserted":0,"baseline":0}
    states=current_states(conn); inserted=0; baseline=0
    for stage,cids in states.items():
        for cid in sorted(cids):
            if conn.execute("SELECT 1 FROM prospect_quality_transitions WHERE candidate_id=? AND stage=?",(cid,stage)).fetchone(): continue
            kind="baseline" if baseline_existing else "entered"
            conn.execute("INSERT OR IGNORE INTO prospect_quality_transitions(id,candidate_id,stage,event_kind,source,observed_at,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (_event_id(cid,stage,observed_at),cid,stage,kind,source,observed_at,json.dumps({"version":VERSION}),observed_at))
            if conn.execute("SELECT changes()").fetchone()[0]:
                if kind=="baseline": baseline+=1
                else: inserted+=1
    return {"phase":PHASE,"available":True,"inserted":inserted,"baseline":baseline}

def daily_counts(conn,start,end):
    if not _table_exists(conn): return None
    out={x:0 for x in STAGES}
    for r in conn.execute("SELECT stage,COUNT(DISTINCT candidate_id) n FROM prospect_quality_transitions WHERE event_kind='entered' AND observed_at>=? AND observed_at<? GROUP BY stage",(start,end)):
        if r["stage"] in out: out[r["stage"]]=int(r["n"] or 0)
    return out
