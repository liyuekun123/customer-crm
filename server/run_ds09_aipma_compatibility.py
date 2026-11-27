from __future__ import annotations
import json
from db import get_conn
import prospect_aipma_directory_provider as A
SOURCE_ID="SRC-IN-ASSOC-AIPMA"
def main():
    c=get_conn(); row=c.execute("SELECT * FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone(); c.close()
    if not row: raise RuntimeError("AIPMA source missing")
    source=dict(row); r=A.recover_source(source,identity_limit=5)
    print(json.dumps({"source_id":SOURCE_ID,"registry":{"enabled":bool(source["is_enabled"]),"crawl_health":source["crawl_health"]},
      "compatibility":{k:r.get(k) for k in ("status","fetch_status","scanned_count","eligible_count","selected_count","verified_count","buyer_ready_count","pilot_ready","filter")},
      "identities":[x.get("company_name") for x in r.get("identities",[])],
      "verified_domains":[(x.get("resolution") or {}).get("domain") for x in r.get("resolutions",[]) if x.get("status")=="verified"],
      "buyer_roles":[{"company":(x.get("identity") or {}).get("company_name"),
        "domain":(x.get("resolution") or {}).get("domain"),
        "fit":(x.get("site_buyer_role") or {}).get("fit"),
        "reason":(x.get("site_buyer_role") or {}).get("reason")}
        for x in r.get("resolutions",[]) if x.get("status")=="verified"]},ensure_ascii=False,indent=2))
if __name__=="__main__": main()
