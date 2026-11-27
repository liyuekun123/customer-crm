"""DS-02A: idempotently seed the first audited free source pool.

This script writes discovery_source_registry metadata. New rows start disabled/source-only.
For existing rows it preserves the current is_enabled state so a later DS-04 pilot activation
is not silently undone. It does not run Discovery, create prospects, or touch outbound queues.
"""
from __future__ import annotations

import json

from db import get_conn, now_str

AUDIT_DATE = "2026-10-05"
ROWS = [
    ("SRC-IN-EXPO-PLASTIVISION","Plastivision India — Confirmed Exhibitors","exhibition","exhibition_directory","India","South Asia",["plastics","rubber","raw_materials","masterbatch","compounding"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.plastivision.org/exhibitorsList.php","js_heavy","high","B","partial",{"audit_status":"conditional_ds03","sample_count":0,"observed":"Public CONFIRMED EXHIBITORS page exposes category filters including Raw Material, but the current text fetch does not expose exhibitor rows.","risk":"Dynamic/JS rendering; company extraction compatibility must be proven in DS-03."}),
    ("SRC-IN-EXPO-CWF","Cable & Wire Fair — Exhibitor List","exhibition","exhibition_directory","India","South Asia",["wire_cable","cable_compound","polymer_additives","hffr","masterbatch"],["Antioxidant","Flame Retardant","HALS"],"https://www.cablewirefair.com/exhibitor-list/","static_html","high","B","healthy",{"audit_status":"passed_source_pool","sample_count":10,"observed":"Public exhibitor rows expose real company names/countries; the list contains polymer/additives/cable-compound companies including Bharti Group of Poly Additives, Blend Colours and Electric Cable Compounds.","risk":"Broad wire/cable show also contains machinery, metals and equipment; Buyer/ICP filtering is mandatory."}),
    ("SRC-IN-ASSOC-GSPMA","GSPMA — Members Directory","association","association_directory","India","South Asia",["plastics","plastic_manufacturing","polymer_processing","packaging"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.gspma.in/membership","internal_profile","high","A","healthy",{"audit_status":"passed_source_pool","sample_count":10,"real_identity":10,"industry_member_context":10,"observed":"Public member search shows company name, address/owner and internal View More profiles; first page provides ten distinct member identities.","risk":"Independent company website is not guaranteed on the list page; DS-03 must resolve internal profiles."}),
    ("SRC-IN-ASSOC-TAPMA","TAPMA — Members","association","association_directory","India","South Asia",["plastics","plastic_manufacturing","polymer_processing"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.tapma.in/v3/members.php","js_heavy","normal","B","partial",{"audit_status":"conditional_ds03","sample_count":7,"observed":"Search-indexed current 2024-2026 member rows expose real plastics companies including DEEJAY PLASTICS, JIN PLAST and RR POLYMERS; direct fetch can return only page shell.","risk":"Dynamic content/limited direct parser visibility; ten-row extraction must be completed in DS-03."}),
    ("SRC-IN-DIR-IPD-MASTERBATCH","India Plastic Directory — Masterbatch & Fillers","public_directory","public_directory","India","South Asia",["masterbatch","plastic_additives","compounding","polymer"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.indiaplasticdirectory.com/companies.php?cat=43&type=cat","internal_profile","high","A","healthy",{"audit_status":"passed_source_pool","sample_count":10,"real_identity":10,"industry_relevant":10,"observed":"Masterbatch & Fillers category exposes 184 companies; first ten are masterbatch/filler/additive/compound companies with descriptions and addresses.","risk":"Some contact details/websites are premium-masked; directory itself remains source-only."}),
    ("SRC-VN-EXPO-VIETNAMPLAS","VietnamPlas — Exhibitor List","exhibition","exhibition_directory","Vietnam","Southeast Asia",["plastics","rubber","masterbatch","compounding","raw_materials"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://vietnamplas.chanchao.com.tw/en/VisitorExhibitor","internal_profile","high","A","healthy",{"audit_status":"passed_source_pool","sample_count":10,"observed":"Official public exhibitor directory is current and exposes hundreds of company profiles with country/booth/product descriptions.","risk":"Large machinery share; filter by Buyer/ICP/product/application. Internal profiles require DS-03 compatibility test."}),
    ("SRC-VN-EXPO-WIRECABLE","Vietnam Wire & Cable Show — Featured Exhibitors","exhibition","exhibition_directory","Vietnam","Southeast Asia",["wire_cable","cable_compound","hffr","polymer_materials"],["Antioxidant","Flame Retardant","HALS"],"https://www.wirecableshow.com/exhibitor/featured-exhibitors.php?market=vietnam&source=vietnam_featured_exhibitors","internal_profile","normal","B","healthy",{"audit_status":"passed_source_pool","sample_count":10,"observed":"Public 2026 Vietnam featured-exhibitor profiles expose company/country/booth/product focus.","risk":"Material/buyer relevance is mixed; only wire/cable compound and additives ICP matches may proceed."}),
    ("SRC-VN-ASSOC-VPA","Vietnam Plastics Association — Members","association","association_directory","Vietnam","Southeast Asia",["plastics","polymer","recycling","plastic_manufacturing"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://vpas.vn/en/members/","internal_profile","high","A","partial",{"audit_status":"conditional_ds03","sample_count":10,"real_identity":10,"industry_relevant":10,"observed":"Current indexed member directory exposes major Vietnamese plastics companies including Stavian Chemicals, Duy Tan Recycling, Tien Phong Plastic, Tin Kim Plastic and Binh Minh Plastics.","risk":"Direct fetch currently times out intermittently; crawl robustness must be proven in DS-03."}),
    ("SRC-VN-ASSOC-VRA","Viet Nam Rubber Association — Member List","association","association_directory","Vietnam","Southeast Asia",["rubber","rubber_products","chemical","polymer_processing"],["Antioxidant","UV Absorber","HALS"],"https://vra.com.vn/thong-tin-hoi-vien/vra-members-directory/list-of-members-of-the-viet-nam-rubber-association.12267.html","static_html","normal","B","healthy",{"audit_status":"passed_source_pool","sample_count":10,"real_identity":10,"observed":"Public list states updated to September 2026. After three individual entries, the next ten rows are distinct corporate members.","risk":"Contains suppliers/traders and person-only rows; Buyer Fit remains mandatory and person rows must be skipped."}),
    ("SRC-VN-DIR-YELLOWPAGES-PLASTICS","Vietnam Yellow Pages — Plastic Companies","public_directory","public_directory","Vietnam","Southeast Asia",["plastics","plastic_manufacturing","engineering_plastics","packaging"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.yellowpages.com.vn/srch/plastic_companies.html","internal_profile","normal","B","healthy",{"audit_status":"passed_source_pool","sample_count":10,"observed":"Public category exposes about one thousand plastic-company listings with business type, market, descriptions and often company website.","risk":"Broad/noisy. Yellow Pages is source-only and each company still requires official-site identity verification."}),
    ("SRC-TH-EXPO-PLASTICS-RUBBER","Plastics & Rubber Thailand — 2026 Exhibitor List","exhibition","exhibition_directory","Thailand","Southeast Asia",["plastics","rubber","masterbatch","chemicals","raw_materials"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.plasticsrubberthailand.com/2026/en/exhibitor_lists.asp","static_html","high","A","healthy",{"audit_status":"passed_source_pool","sample_count":10,"real_identity":10,"observed":"Official list exposes 90 exhibitors with booth/country and includes chemical/polymer/masterbatch companies such as King Color, Natthawat Chemical, PTT Global Chemical and Universal Masterbatch.","risk":"Also includes machinery/equipment/institutes; Buyer/ICP filtering is required."}),
    ("SRC-TH-EXPO-INTERPLAS","InterPlas Thailand 2027 — Exhibitor Search","exhibition","exhibition_directory","Thailand","Southeast Asia",["plastics","chemicals","raw_materials","sustainable_materials","compounding"],["Antioxidant","UV Absorber","HALS","Flame Retardant"],"https://www.interplasthailand.com/en-gb/for-visitors/search-for-exhibitors.html","js_heavy","high","A","partial",{"audit_status":"conditional_ds03","sample_count":0,"observed":"Public 2027 search reports 305 exhibitors, including 70 Chemicals & Raw Materials and 46 Distributor/Agent/Importer/Trader/Wholesaler entries.","risk":"Dynamic Reed interface; stable extraction requires DS-03. Do not persist transient accessToken URLs."}),
    ("SRC-TH-ASSOC-TBIA","Thai Bioplastics Industry Association — Members","association","association_directory","Thailand","Southeast Asia",["bioplastics","plastics","resins","packaging","polymer"],["Antioxidant","UV Absorber","HALS"],"https://www.tbia.or.th/members/","static_html","normal","B","healthy",{"audit_status":"passed_source_pool","sample_count":10,"real_identity":10,"observed":"Public current-member page exposes corporate identities including Thantawan Industry, Kuraray Thailand, BASF Thailand and IRPC.","risk":"Also includes university, food/sugar and service organizations; only ICP-matched companies may proceed."}),
    ("SRC-TH-ASSOC-THAIPACK","Thai Packaging Association — Ordinary Members","association","association_directory","Thailand","Southeast Asia",["packaging","plastic_packaging","film","polymer_processing"],["Antioxidant","UV Absorber","HALS"],"https://www.thaipackaging.net/listing-category/ordinary-member/","internal_profile","normal","B","healthy",{"audit_status":"conditional_ds03","sample_count":10,"observed":"Public ordinary-member directory exposes company identities/business descriptions; plastic film, bags, pellets/colour and plastic packaging members are present.","risk":"Also contains printing, paper, logistics and machinery; direct enable would be too broad without category/ICP filtering."}),
    ("SRC-TH-DIR-OIE-PACKAGING","Thailand OIE — Packaging Entrepreneur Database","public_directory","public_directory","Thailand","Southeast Asia",["plastic_packaging","packaging","polymer_processing","manufacturing"],["Antioxidant","UV Absorber","HALS"],"https://packaging.oie.go.th/entrepreneurs","static_html","high","A","healthy",{"audit_status":"passed_source_pool","sample_count":10,"real_identity":10,"observed":"Official Office of Industrial Economics database exposes 2,124 entrepreneur records with company, location, packaging type and business type.","risk":"Contains non-plastic packaging; future runs must filter plastic packaging then verify Buyer Fit."}),
]

SQL = """INSERT INTO discovery_source_registry(
 id,source_name,source_type,provider_type,country,region,
 industry_tags_json,product_category_tags_json,entry_url,access_mode,
 is_public,is_enabled,priority,quality_tier,crawl_health,last_checked_at,
 last_success_at,last_error,notes,source_only,created_at,updated_at
) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(id) DO UPDATE SET
 source_name=excluded.source_name, source_type=excluded.source_type,
 provider_type=excluded.provider_type, country=excluded.country,
 region=excluded.region, industry_tags_json=excluded.industry_tags_json,
 product_category_tags_json=excluded.product_category_tags_json,
 entry_url=excluded.entry_url, access_mode=excluded.access_mode,
 is_public=1, priority=excluded.priority,
 quality_tier=excluded.quality_tier, crawl_health=excluded.crawl_health,
 last_checked_at=excluded.last_checked_at,
 last_success_at=excluded.last_success_at, last_error=excluded.last_error,
 notes=excluded.notes, source_only=1, updated_at=excluded.updated_at"""


def seed(conn) -> int:
    now = now_str()
    for row in ROWS:
        (
            source_id,name,source_type,provider_type,country,region,industries,
            products,url,access,priority,tier,health,audit,
        ) = row
        note = {
            "phase": "DS-02A",
            "audit_date": AUDIT_DATE,
            "enable_decision": "disabled_pending_ds03",
            **audit,
        }
        conn.execute(SQL, (
            source_id,name,source_type,provider_type,country,region,
            json.dumps(industries,ensure_ascii=False),
            json.dumps(products,ensure_ascii=False),
            url,access,1,0,priority,tier,health,now,
            now if health == "healthy" else None,
            None if health == "healthy" else audit["risk"],
            json.dumps(note,ensure_ascii=False,sort_keys=True),
            1,now,now,
        ))
    conn.commit()
    return len(ROWS)


def main() -> None:
    conn = get_conn()
    try:
        print("inserted_or_updated", seed(conn))
        print("total", conn.execute("SELECT COUNT(*) FROM discovery_source_registry").fetchone()[0])
        print("enabled", conn.execute("SELECT COUNT(*) FROM discovery_source_registry WHERE is_enabled=1").fetchone()[0])
        print("source_only", conn.execute("SELECT COUNT(*) FROM discovery_source_registry WHERE source_only=1").fetchone()[0])
        print("countries", [tuple(r) for r in conn.execute("SELECT country,COUNT(*) FROM discovery_source_registry GROUP BY country ORDER BY country")])
        print("types", [tuple(r) for r in conn.execute("SELECT source_type,COUNT(*) FROM discovery_source_registry GROUP BY source_type ORDER BY source_type")])
        print("health", [tuple(r) for r in conn.execute("SELECT crawl_health,COUNT(*) FROM discovery_source_registry GROUP BY crawl_health ORDER BY crawl_health")])
        print("tiers", [tuple(r) for r in conn.execute("SELECT quality_tier,COUNT(*) FROM discovery_source_registry GROUP BY quality_tier ORDER BY quality_tier")])
    finally:
        conn.close()


if __name__ == "__main__":
    main()
