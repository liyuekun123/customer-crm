from __future__ import annotations
import json
from db import get_conn, now_str

ROWS = (
    (
        "SRC-EU-META-EUPC","EuPC - National Plastics Associations","association","association_index",
        None,"Europe","https://www.plasticsconverters.eu/members","static_html","B","healthy",
        {"phase":"DS-09-07","role":"meta_source_discovery","auto_company_output":False,
         "observed":"EuPC directs company-list discovery to its national association members."},
    ),
    (
        "SRC-FR-ASSOC-POLYVIA","Polyvia - Entreprises de la plasturgie","association","association_directory",
        "France","Europe","https://www.polyvia.fr/fr/entreprises-plasturgie","static_html","A","healthy",
        {"phase":"DS-09-07","parent_source_id":"SRC-EU-META-EUPC","pilot_status":"disabled_pending_compatibility",
         "auto_first_touch":False,"observed":"Public directory exposes ~1300 member profiles; profiles may expose phone, address and official website."},
    ),
    (
        "SRC-NL-ASSOC-NRK","NRK - Onze leden","association","association_directory",
        "Netherlands","Europe","https://www.nrk.nl/over-de-federatie-nrk/onze-leden","static_html","A","healthy",
        {"phase":"DS-09-07","parent_source_id":"SRC-EU-META-EUPC","status":"discovered_not_implemented",
         "auto_first_touch":False},
    ),
    (
        "SRC-IT-ASSOC-UNIONPLAST","Federazione Gomma Plastica / Unionplast - Aziende Associate","association","association_directory",
        "Italy","Europe","https://www.federazionegommaplastica.it/aziende-associate/","static_html","A","healthy",
        {"phase":"DS-09-07","parent_source_id":"SRC-EU-META-EUPC","status":"discovered_not_implemented",
         "auto_first_touch":False},
    ),
)


def main():
    conn=get_conn(); now=now_str()
    for sid,name,stype,provider,country,region,url,access,quality,health,notes in ROWS:
        conn.execute(
            """INSERT INTO discovery_source_registry(
               id,source_name,source_type,provider_type,country,region,industry_tags_json,
               product_category_tags_json,entry_url,access_mode,is_public,is_enabled,priority,
               quality_tier,crawl_health,last_checked_at,last_success_at,last_error,notes,
               source_only,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 source_name=excluded.source_name,entry_url=excluded.entry_url,
                 notes=excluded.notes,updated_at=excluded.updated_at""",
            (
                sid,name,stype,provider,country,region,
                json.dumps(["plastics","polymer_processing","converters"]),
                json.dumps(["Antioxidant","UV Absorber","HALS","Flame Retardant"]),
                url,access,1,0,"high",quality,health,now,None,None,
                json.dumps(notes,ensure_ascii=False,sort_keys=True),1,now,now,
            ),
        )
    conn.commit()
    print(json.dumps([r[0] for r in ROWS]))
    conn.close()


if __name__=="__main__":
    main()
