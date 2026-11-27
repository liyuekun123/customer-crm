from __future__ import annotations
import json
from db import get_conn
import prospect_plexconcil_provider as P
SOURCE_ID="SRC-IN-TRADE-PLEXCONCIL"
def main():
    c=get_conn()
    try:
        row=c.execute("SELECT * FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone()
        if not row: raise RuntimeError("seed PLEXCONCIL first")
        r=P.recover_source(dict(row))
        print(json.dumps({"source_id":SOURCE_ID,"registry":{"enabled":bool(row["is_enabled"]),"crawl_health":row["crawl_health"]},
          "compatibility":{k:r.get(k) for k in ("status","fetch_status","scanned_count","eligible_count","selected_count","pilot_ready","trade_signal_status","filter")},
          "identities":r.get("identities")},ensure_ascii=False,indent=2))
    finally: c.close()
if __name__=="__main__": main()
