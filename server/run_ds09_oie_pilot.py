"""Run one isolated bounded DS-09-01 OIE pilot through the existing discovery funnel."""
from __future__ import annotations
import json
from db import get_conn
import prospect_discovery_run_service as RUN
import prospect_source_pilot as PILOT

SOURCE_ID="SRC-TH-DIR-OIE-PACKAGING"
PRODUCT_SCOPE=["AO-1010","UV-531","HALS-770"]

def counts(conn):
    return {t:int(conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]) for t in
        ("prospect_candidates","customers","email_outbox","whatsapp_outbox","tasks")}

def main():
    conn=get_conn()
    try:
        before=counts(conn)
        created=RUN.create_run(conn,product_codes=PRODUCT_SCOPE,country="Thailand",candidate_limit=5,
            created_by="ds09_oie_pilot",strategy_context={"source_pilot":{"enabled":True,"source_first":True,
            "source_ids":[SOURCE_ID],"max_queries_total":1,"source_result_cap":PILOT.PILOT_SOURCE_RESULT_CAP,
            "auto_first_touch":False,"prefilter_version":PILOT.PREFILTER_VERSION}})
        result=RUN.execute_run(conn,created["id"])
        after=counts(conn)
        safety={k+"_unchanged":after[k]==before[k] for k in ("customers","email_outbox","whatsapp_outbox","tasks")}
        if not all(safety.values()): raise RuntimeError("DS-09-01 safety invariant failed: "+json.dumps(safety))
        print(json.dumps({"created":created,"result":result,"before":before,"after":after,"safety":safety},ensure_ascii=False,default=str))
    finally: conn.close()

if __name__=="__main__": main()
