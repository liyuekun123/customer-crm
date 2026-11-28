"""SLO-09 quality transition ledger."""
from __future__ import annotations
import hashlib, json
from prospect_score_repository import ProspectScoreRepository
STAGES=("buyer_icp","application_ready","development_ready")
PHASE="SLO-09"
VERSION="acquisition-quality-transition-ledger-v1"

def _table_exists(conn,*,repository=None):
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    return bool(repo.row("transition_table"))

def _event_id(candidate_id,stage,observed_at):
    return "AQT-"+hashlib.sha1((candidate_id+"|"+stage+"|"+observed_at).encode()).hexdigest()[:20]

def current_states(conn,*,repository=None):
    import acquisition_supply_slo as SLO
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    app_map,purchase_map=SLO._latest_signal_maps(conn,repository=repo)
    contacts=SLO._verified_contact_set(conn,repository=repo)
    products=SLO._specific_product_set(conn,repository=repo)
    out={x:set() for x in STAGES}
    for row in repo.rows("all_candidates"):
        c=dict(row); cid=str(c["id"])
        if not SLO._is_active_candidate(c): continue
        if str(c.get("buyer_fit") or "") in SLO.VALID_BUYER_FITS: out["buyer_icp"].add(cid)
        app=(app_map.get(cid) or {}).get("metadata") or {}
        purchase=(purchase_map.get(cid) or {}).get("metadata") or {}
        if SLO._application_ready(app): out["application_ready"].add(cid)
        if SLO._development_ready(c,app_meta=app,purchase_meta=purchase,verified_contacts=contacts,specific_products=products):
            out["development_ready"].add(cid)
    return out

def capture(conn,observed_at,source="supply_reconcile",baseline_existing=False,*,repository=None):
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    if not _table_exists(conn,repository=repo): return {"phase":PHASE,"available":False,"inserted":0,"baseline":0}
    states=current_states(conn,repository=repo); inserted=0; baseline=0
    for stage,cids in states.items():
        for cid in sorted(cids):
            if repo.row("transition_exists",cid,stage): continue
            kind="baseline" if baseline_existing else "entered"
            if repo.insert_transition(_event_id(cid,stage,observed_at),cid,stage,kind,source,observed_at,json.dumps({"version":VERSION}),observed_at):
                if kind=="baseline": baseline+=1
                else: inserted+=1
    return {"phase":PHASE,"available":True,"inserted":inserted,"baseline":baseline}

def daily_counts(conn,start,end,*,repository=None):
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    if not _table_exists(conn,repository=repo): return None
    out={x:0 for x in STAGES}
    for r in repo.rows("transition_counts",start,end):
        if r["stage"] in out: out[r["stage"]]=int(r["n"] or 0)
    return out
