from __future__ import annotations
import json
from db import get_conn, now_str

SOURCE_ID = "SRC-BR-ASSOC-ABIPLAST"


def main():
    conn = get_conn()
    now = now_str()
    notes = json.dumps({
        "audit_status": "ds09_source_audit_passed",
        "phase": "DS-09-06",
        "auto_first_touch": False,
        "pilot_status": "disabled_pending_compatibility",
        "observed": (
            "Public ABIPLAST associates iframe exposes company, website, email, phone, "
            "products, resins, processing methods and industry segments. Endpoint uses "
            "intermittent anti-bot protection, so adapter uses bounded browser-like retries."
        ),
    }, ensure_ascii=False)
    conn.execute(
        """INSERT INTO discovery_source_registry(
           id,source_name,source_type,provider_type,country,region,
           industry_tags_json,product_category_tags_json,entry_url,access_mode,
           is_public,is_enabled,priority,quality_tier,crawl_health,last_checked_at,
           last_success_at,last_error,notes,source_only,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             source_name=excluded.source_name,entry_url=excluded.entry_url,
             notes=excluded.notes,updated_at=excluded.updated_at""",
        (
            SOURCE_ID, "ABIPLAST - Associates Directory", "association", "association_directory",
            "Brazil", "South America",
            json.dumps(["plastics","polymer_processing","packaging","recycling"]),
            json.dumps(["Antioxidant","UV Absorber","HALS","Flame Retardant"]),
            "https://restrito.abiplast.org.br/associados", "js_heavy",
            1, 0, "high", "A", "partial", now, None, None, notes, 1, now, now,
        ),
    )
    conn.commit()
    print(SOURCE_ID)
    conn.close()


if __name__ == "__main__":
    main()
