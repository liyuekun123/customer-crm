"""Read-only DS-09-03 MPMA compatibility check."""
from __future__ import annotations
import json
from db import get_conn
import prospect_mpma_directory_provider as MPMA

SOURCE_ID="SRC-MY-ASSOC-MPMA"
def main():
    conn=get_conn()
    row=conn.execute("SELECT * FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone()
    conn.close()
    if not row: raise RuntimeError("MPMA source missing")
    source=dict(row)
    report=MPMA.recover_source(source,identity_limit=5)
    print(json.dumps({"source_id":SOURCE_ID,
      "registry":{"enabled":bool(source["is_enabled"]),"crawl_health":source["crawl_health"]},
      "compatibility":{k:report.get(k) for k in ("status","fetch_status","scanned_count","eligible_count","selected_count","verified_count","buyer_ready_count","pilot_ready","filter")},
      "identities":[x.get("company_name") for x in report.get("identities",[])],
      "verified_domains":[(x.get("resolution") or {}).get("domain") for x in report.get("resolutions",[]) if x.get("status")=="verified"],
      "buyer_roles":[{"company":(x.get("identity") or {}).get("company_name"),"domain":(x.get("resolution") or {}).get("domain"),"fit":(x.get("site_buyer_role") or {}).get("fit"),"reason":(x.get("site_buyer_role") or {}).get("reason")} for x in report.get("resolutions",[]) if x.get("status")=="verified"]},
      ensure_ascii=False,indent=2))
if __name__=="__main__": main()
