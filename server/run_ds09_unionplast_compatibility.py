from __future__ import annotations
import json
from db import get_conn
import prospect_unionplast_provider as P

SOURCE_ID="SRC-IT-ASSOC-UNIONPLAST"


def main():
    conn=get_conn()
    try:
        row=conn.execute("SELECT * FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone()
        if not row: raise RuntimeError("Unionplast source missing")
        report=P.recover_source(dict(row))
        print(json.dumps({
            "source_id":SOURCE_ID,
            "registry":{"enabled":bool(row["is_enabled"]),"crawl_health":row["crawl_health"]},
            "compatibility":{k:report.get(k) for k in (
                "status","fetch_status","scanned_count","eligible_count","selected_count",
                "verified_count","buyer_ready_count","pilot_ready","filter",
            )},
            "identities":[{
                "company_name":x.get("company_name"),"category":x.get("category"),
                "activity":x.get("activity"),"website":x.get("website"),
                "email":x.get("email"),"phone":x.get("phone"),"score":P.profile_score(x),
            } for x in report.get("identities") or []],
            "buyer_roles":[{
                "company":(x.get("identity") or {}).get("company_name"),
                "domain":(x.get("resolution") or {}).get("domain"),
                "fit":(x.get("site_buyer_role") or {}).get("fit"),
                "reason":(x.get("site_buyer_role") or {}).get("reason"),
            } for x in report.get("resolutions") or [] if x.get("status")=="verified"],
        },ensure_ascii=False,indent=2))
    finally:
        conn.close()


if __name__=="__main__":
    main()
