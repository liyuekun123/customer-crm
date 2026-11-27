"""Register DS-09-04 AIPMA disabled pending compatibility acceptance."""
from __future__ import annotations
import json
from db import get_conn,now_str
SOURCE_ID="SRC-IN-ASSOC-AIPMA"
def main():
    c=get_conn(); now=now_str()
    notes=json.dumps({"audit_status":"ds09_source_audit_passed","phase":"DS-09-04","auto_first_touch":False,
      "pilot_status":"disabled_pending_compatibility","observed":"Public AIPMA directory exposes company, category, products, contacts, email and website."})
    c.execute("""INSERT INTO discovery_source_registry(id,source_name,source_type,provider_type,country,region,
      industry_tags_json,product_category_tags_json,entry_url,access_mode,is_public,is_enabled,priority,quality_tier,
      crawl_health,last_checked_at,last_success_at,last_error,notes,source_only,created_at,updated_at)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(id) DO UPDATE SET source_name=excluded.source_name,entry_url=excluded.entry_url,notes=excluded.notes,updated_at=excluded.updated_at""",
      (SOURCE_ID,"AIPMA - Members Directory","association","association_directory","India","South Asia",
       json.dumps(["plastics","compounding","masterbatch","polymer_processing"]),json.dumps(["Antioxidant","UV Absorber","HALS","Flame Retardant"]),
       "https://www.aipma.net/members-directory/","static_html",1,0,"high","A","partial",now,None,None,notes,1,now,now))
    c.commit(); print(SOURCE_ID); c.close()
if __name__=="__main__": main()
