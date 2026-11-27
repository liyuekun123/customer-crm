from __future__ import annotations
import json
from db import get_conn
import prospect_abiplast_provider as A

SOURCE_ID = "SRC-BR-ASSOC-ABIPLAST"


def main():
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM discovery_source_registry WHERE id=?", (SOURCE_ID,)).fetchone()
        if not row:
            raise RuntimeError("seed ABIPLAST first")
        report = A.recover_source(dict(row))
        payload = {
            "source_id": SOURCE_ID,
            "registry": {"enabled": bool(row["is_enabled"]), "crawl_health": row["crawl_health"]},
            "compatibility": {
                k: report.get(k) for k in (
                    "status","fetch_status","scanned_count","eligible_count","selected_count",
                    "verified_count","buyer_ready_count","pilot_ready","filter",
                )
            },
            "identities": [
                {
                    "company_name": x.get("company_name"), "website": x.get("website"),
                    "process": x.get("process"), "products": x.get("products"),
                    "resins": x.get("resins"), "score": A.buyer_score(x),
                }
                for x in report.get("identities") or []
            ],
            "buyer_roles": [
                {
                    "company": (x.get("identity") or {}).get("company_name"),
                    "domain": (x.get("resolution") or {}).get("domain"),
                    "fit": (x.get("site_buyer_role") or {}).get("fit"),
                    "reason": (x.get("site_buyer_role") or {}).get("reason"),
                }
                for x in report.get("resolutions") or [] if x.get("status") == "verified"
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
