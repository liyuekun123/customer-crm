"""Read-only DS-09-02 compatibility check for Vietnam Plastics Association."""
from __future__ import annotations
import json
from db import get_conn
import prospect_source_registry as REG
import prospect_vpa_members_provider as VPA

SOURCE_ID="SRC-VN-ASSOC-VPA"

def main():
    conn=get_conn()
    try:
        source=next(x for x in REG.list_sources(conn,country="Vietnam") if x["id"]==SOURCE_ID)
        report=VPA.recover_source(source,identity_limit=5)
        payload={
            "source_id":SOURCE_ID,
            "registry":{"enabled":source.get("is_enabled"),"crawl_health":source.get("crawl_health")},
            "compatibility":{k:report.get(k) for k in (
                "status","fetch_status","scanned_count","eligible_count",
                "selected_count","verified_count","pilot_ready","filter"
            )},
            "identities":[x.get("company_name") for x in report.get("identities") or []],
            "verified_domains":[
                (x.get("resolution") or {}).get("domain")
                for x in report.get("resolutions") or []
                if x.get("status")=="verified"
            ],
        }
        print(json.dumps(payload,ensure_ascii=False,indent=2))
    finally:
        conn.close()

if __name__=="__main__":
    main()
