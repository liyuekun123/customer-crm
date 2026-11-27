from __future__ import annotations
import json
from pathlib import Path
from db import get_conn
import prospect_discovery_run_service as RUN
import prospect_source_pilot as PILOT
SOURCE_ID="SRC-IN-ASSOC-AIPMA"
PRODUCT_SCOPE=["AO-1010","AO-1076","AO-168","UV-531","HALS-770","DBDPE","FR-245"]
REPORT=Path(__file__).parent/"data"/"ds09_aipma_pilot_20261006.json"
def counts(c):
    return {t:int(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in ("prospect_candidates","customers","email_outbox","whatsapp_outbox","discovery_runs","tasks")}
def main():
    c=get_conn()
    try:
        before=counts(c)
        created=RUN.create_run(c,product_codes=PRODUCT_SCOPE,country="India",candidate_limit=2,created_by="ds04_pilot",
          strategy_context={"source_pilot":{"enabled":True,"source_first":True,"source_ids":[SOURCE_ID],
          "max_queries_total":1,"source_result_cap":PILOT.PILOT_SOURCE_RESULT_CAP,
          "auto_first_touch":False,"prefilter_version":PILOT.PREFILTER_VERSION}})
        result=RUN.execute_run(c,created["id"],searcher=lambda query,limit: [])
        after=counts(c); model=PILOT.read_model(c,run_id=created["id"])
        safety={"customers_unchanged":after["customers"]==before["customers"],
          "email_outbox_unchanged":after["email_outbox"]==before["email_outbox"],
          "whatsapp_outbox_unchanged":after["whatsapp_outbox"]==before["whatsapp_outbox"],
          "tasks_unchanged":after["tasks"]==before["tasks"]}
        if not all(safety.values()): raise RuntimeError("AIPMA pilot safety invariant failed: "+json.dumps(safety))
        payload={"version":"ds09-04-aipma-pilot-v1","source_id":SOURCE_ID,"product_scope":PRODUCT_SCOPE,
          "before":before,"after":after,"safety":safety,"created":created,"result":result,"read_model":model}
        REPORT.write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps(payload,ensure_ascii=False,indent=2))
    finally: c.close()
if __name__=="__main__": main()
