from __future__ import annotations
import json
from db import get_conn,now_str
SOURCE_ID="SRC-IN-TRADE-PLEXCONCIL"
def main():
    c=get_conn(); now=now_str()
    notes=json.dumps({"phase":"DS-09-05","company_source":"public_members_directory",
      "trade_signal":"separate_evidence_only","auto_first_touch":False,"pilot":"disabled_pending_compatibility"},sort_keys=True)
    c.execute("""INSERT OR REPLACE INTO discovery_source_registry
      (id,source_name,source_type,provider_type,country,region,entry_url,access_mode,is_public,is_enabled,priority,quality_tier,crawl_health,source_only,notes,created_at,updated_at)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (SOURCE_ID,"PLEXCONCIL - Members Directory","trade","association_directory","India","South Asia",
       "https://plexconcil.org/member/directory/1000","js_heavy",1,0,"high","A","healthy",1,notes,now,now))
    c.commit(); c.close(); print(SOURCE_ID)
if __name__=="__main__": main()
