"""Register DS-09-03 MPMA source disabled until compatibility acceptance."""
from __future__ import annotations
import json
from db import get_conn, now_str

SOURCE_ID="SRC-MY-ASSOC-MPMA"

def main():
    conn=get_conn(); now=now_str()
    notes=json.dumps({"audit_status":"ds09_source_audit_passed","phase":"DS-09-03",
        "auto_first_touch":False,"pilot_status":"disabled_pending_compatibility",
        "observed":"Official MPMA Plastics Industry Directory exposes member profiles and structured business/process/product indices."})
    conn.execute("""INSERT INTO discovery_source_registry(
      id,source_name,source_type,provider_type,country,region,industry_tags_json,product_category_tags_json,
      entry_url,access_mode,is_public,is_enabled,priority,quality_tier,crawl_health,last_checked_at,last_success_at,last_error,
      notes,source_only,created_at,updated_at)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(id) DO UPDATE SET source_name=excluded.source_name,entry_url=excluded.entry_url,
      notes=excluded.notes,updated_at=excluded.updated_at""",
      (SOURCE_ID,"MPMA - Plastics Industry Directory","association","association_directory","Malaysia","Southeast Asia",
       json.dumps(["plastics","compounding","masterbatch","polymer_processing"]),
       json.dumps(["Antioxidant","UV Absorber","HALS","Flame Retardant"]),
       "https://www.plasticsdirectory.org.my/all-members","static_html",1,0,"high","A","partial",
       now,None,None,notes,1,now,now))
    conn.commit()
    row=dict(conn.execute("SELECT id,is_enabled,crawl_health,quality_tier,entry_url FROM discovery_source_registry WHERE id=?",(SOURCE_ID,)).fetchone())
    print(json.dumps(row,ensure_ascii=False,indent=2)); conn.close()
if __name__=="__main__": main()
