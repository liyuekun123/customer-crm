"""Persisted, conservative Prospect Discovery settings.

Settings affect only newly-created Discovery Runs. Each new run snapshots the
core thresholds/budgets so later edits do not rewrite the semantics of an
already-created run or its candidates.
"""
from __future__ import annotations
import json
import logging
from urllib.parse import urlparse

import services as SV
from db import now_str
import prospect_discovery_service as PDS
import prospect_discovery_seed as PSEED
import prospect_source_registry as PSRC

logger = logging.getLogger(__name__)

DEFAULT_CORE={
    "qualified_threshold":60,
    "review_threshold":45,
    "website_research_budget":3,
}
PRIORITIES={"high","normal","low"}
AUTO_PROVIDER_TYPES={"exhibition_directory","association_directory","public_directory"}


def _json(raw, default):
    try:
        v=json.loads(raw or "")
        return v if isinstance(v,type(default)) else default
    except (TypeError,json.JSONDecodeError): return default


def validate_core(core:dict)->dict:
    out=dict(DEFAULT_CORE)
    out.update({k:core[k] for k in DEFAULT_CORE if k in core})
    out={k:int(v) for k,v in out.items()}
    if not 40 <= out["qualified_threshold"] <= 90: raise ValueError("qualified_threshold must be 40..90")
    if not 20 <= out["review_threshold"] <= 80: raise ValueError("review_threshold must be 20..80")
    if not 1 <= out["website_research_budget"] <= 8: raise ValueError("website_research_budget must be 1..8")
    return out


def _public_urls(values)->list[str]:
    out=[]
    for raw in values or []:
        u=str(raw or "").strip()
        if not u: continue
        p=urlparse(u); host=(p.hostname or "").lower()
        if p.scheme not in {"http","https"} or not host or host in {"localhost","127.0.0.1","::1"}:
            raise ValueError("provider directory_urls must contain public http/https URLs")
        if u not in out: out.append(u)
    if len(out)>10: raise ValueError("provider directory_urls max 10")
    return out


def seed_defaults(conn, now:str|None=None)->None:
    from database_access import sql_for
    now=now or now_str()
    PSEED.sync_catalog_products(conn, now)
    conn.execute(
        sql_for(
            conn,
            sqlite="INSERT OR IGNORE INTO discovery_settings(setting_key,value_json,updated_at) VALUES('core',?,?)",
            pg="INSERT INTO discovery_settings(setting_key,value_json,updated_at) VALUES('core',%s,%s) ON CONFLICT (setting_key) DO NOTHING",
        ),
        (json.dumps(DEFAULT_CORE),now),
    )
    for region,countries in PDS.COUNTRY_REGIONS.items():
        for country in countries:
            conn.execute(
                sql_for(
                    conn,
                    sqlite="""INSERT OR IGNORE INTO discovery_countries(country,region,is_enabled,priority,created_at,updated_at)
                                VALUES(?,?,1,'normal',?,?)""",
                    pg="""INSERT INTO discovery_countries(country,region,is_enabled,priority,created_at,updated_at)
                          VALUES(%s,%s,1,'normal',%s,%s)
                          ON CONFLICT (country) DO NOTHING""",
                ),
                (country,region,now,now),
            )
    for pid,ptype,label in (
      ("exhibition-public","exhibition_directory","Public Exhibition Directories"),
      ("association-public","association_directory","Public Association Directories"),
      ("public-directory","public_directory","Public Company Directories"),
    ):
        conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO discovery_providers(provider_id,provider_type,display_name,is_enabled,config_json,created_at,updated_at)
                            VALUES(?,?,?,0,'{"directory_urls":[]}',?,?)""",
                pg="""INSERT INTO discovery_providers(provider_id,provider_type,display_name,is_enabled,config_json,created_at,updated_at)
                      VALUES(%s,%s,%s,0,'{"directory_urls":[]}',%s,%s)
                      ON CONFLICT (provider_id) DO NOTHING""",
            ),
            (pid,ptype,label,now,now),
        )
    seed_lanjing_maps_sources(conn, now=now)


def seed_lanjing_maps_sources(conn, now: str | None = None) -> int:
    """Idempotently seed Lanjing's 15 narrow-query Google Maps supplement sources."""
    from database_access import sql_for
    import prospect_lanjing_maps_provider as PLANJING_MAPS

    now = now or now_str()
    seeded = 0
    industry_tags = json.dumps(["masterbatch", "compounding", "pvc_compound", "agricultural_film"])
    product_tags = json.dumps(["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"])
    for mcountry, mcfg in PLANJING_MAPS.COUNTRY_PLACES_CONFIG.items():
        msid = f"SRC-LANJING-MAPS-{mcfg['cc']}"
        mregion = str(mcfg["region"])
        murl = f"https://maps.google.com/?q=lanjing-maps-{mcfg['cc']}"
        mname = f"Google Maps Masterbatch & Compounding Supplement — {mcountry}"
        notes_json = json.dumps(
            {
                "provider": "lanjing_google_maps_places",
                "tier": "supplementary_narrow_vertical",
                "narrow_verticals": ["masterbatch", "compounding", "pvc_cable_compound", "agricultural_film"],
                "mega_group_blacklist": True,
                "shared_account": "ouyuan_google_places_with_serper_fallback",
                "captcha": False,
                "login_required": False,
            },
            ensure_ascii=False,
        )
        try:
            cur = conn.execute(
                sql_for(
                    conn,
                    sqlite="""INSERT OR IGNORE INTO discovery_source_registry
                       (id,source_name,source_type,provider_type,country,region,entry_url,
                        access_mode,industry_tags_json,product_category_tags_json,
                        is_public,is_enabled,source_only,priority,quality_tier,crawl_health,
                        notes,created_at,updated_at)
                       VALUES(?,?,'public_directory','public_directory',?,?,?,'static_html',?,?,1,1,1,'normal','B','healthy',?,?,?)""",
                    pg="""INSERT INTO discovery_source_registry
                       (id,source_name,source_type,provider_type,country,region,entry_url,
                        access_mode,industry_tags_json,product_category_tags_json,
                        is_public,is_enabled,source_only,priority,quality_tier,crawl_health,
                        notes,created_at,updated_at)
                       VALUES(%s,%s,'public_directory','public_directory',%s,%s,%s,'static_html',%s,%s,1,1,1,'normal','B','healthy',%s,%s,%s)
                       ON CONFLICT (id) DO NOTHING""",
                ),
                (msid, mname, mcountry, mregion, murl, industry_tags, product_tags, notes_json, now, now),
            )
            if getattr(cur, "rowcount", 0) and int(cur.rowcount) > 0:
                seeded += 1
        except Exception as exc:
            logger.warning("seed Lanjing Maps source %s failed: %s: %s", msid, type(exc).__name__, exc)
    return seeded


def get_core(conn,*,repository=None)->dict:
    if repository is None:
        row=conn.execute("SELECT value_json FROM discovery_settings WHERE setting_key='core'").fetchone()
    else:
        row=repository.setting("core")
    return validate_core(_json(row["value_json"],{}) if row else {})


def country_setting(conn,country:str):
    row=conn.execute("SELECT * FROM discovery_countries WHERE country=?",(country,)).fetchone()
    return dict(row) if row else None


def new_run_snapshot(conn)->dict:
    return {"core":get_core(conn),"settings_version":"v1","captured_at":now_str()}


def get_settings(conn, *, seed:bool=True)->dict:
    # Writable creation and mutation flows can request an initial seed;
    # API GET must pass seed=False so a page refresh cannot lock the DB.
    if seed:
        seed_defaults(conn)
    products=[]
    for r in conn.execute("SELECT * FROM discovery_products ORDER BY category,product_code"):
        d=dict(r)
        for key in ("exact_keywords_json","generic_keywords_json","application_keywords_json","buyer_type_keywords_json","negative_keywords_json"):
            d[key[:-5]]=_json(d.get(key),[])
        products.append(d)
    countries=[dict(r) for r in conn.execute("SELECT * FROM discovery_countries ORDER BY region,country")]
    providers=[]
    for r in conn.execute("SELECT * FROM discovery_providers ORDER BY provider_type,provider_id"):
        d=dict(r); d["config"]=_json(d.pop("config_json"),{}); providers.append(d)
    providers.insert(0,{"provider_id":"web-search","provider_type":"web_search","display_name":"Web Search","is_enabled":1,"fixed":True,"config":{}})
    providers.extend([
      {"provider_id":"importyeti-manual","provider_type":"manual_trade_evidence","display_name":"ImportYeti Manual Evidence","is_enabled":1,"fixed":True,"mode":"manual","config":{}},
      {"provider_id":"market-reference","provider_type":"market_reference","display_name":"Trade Map / Comtrade Market Reference","is_enabled":1,"fixed":True,"mode":"reference","config":{}},
    ])
    return {"core":get_core(conn),"products":products,"countries":countries,"providers":providers,"source_registry":PSRC.read_model(conn)}


def save_settings(conn,payload:dict,actor="web")->dict:
    seed_defaults(conn); now=now_str(); changed=0
    if "core" in payload:
        core=validate_core(payload.get("core") or {})
        old=get_core(conn)
        if core!=old:
            conn.execute("UPDATE discovery_settings SET value_json=?,updated_at=? WHERE setting_key='core'",(json.dumps(core,sort_keys=True),now))
            SV.log_change(conn,"discovery_settings","core","value_json",json.dumps(old,sort_keys=True),json.dumps(core,sort_keys=True),"Discovery Settings",actor); changed+=1
    known_products={r["product_code"] for r in conn.execute("SELECT product_code FROM discovery_products")}
    for item in payload.get("products") or []:
        code=str(item.get("product_code") or "").strip()
        if code not in known_products: raise ValueError(f"unknown product_code: {code}")
        enabled=1 if bool(item.get("is_enabled")) else 0
        old=conn.execute("SELECT is_active FROM discovery_products WHERE product_code=?",(code,)).fetchone()["is_active"]
        if int(old)!=enabled:
            conn.execute("UPDATE discovery_products SET is_active=?,updated_at=? WHERE product_code=?",(enabled,now,code))
            SV.log_change(conn,"discovery_products",code,"is_active",old,enabled,"Discovery Settings",actor); changed+=1
    known_countries={r["country"] for r in conn.execute("SELECT country FROM discovery_countries")}
    for item in payload.get("countries") or []:
        country=str(item.get("country") or "").strip(); priority=str(item.get("priority") or "normal").strip().lower()
        if country not in known_countries: raise ValueError(f"unknown country: {country}")
        if priority not in PRIORITIES: raise ValueError(f"invalid country priority: {priority}")
        enabled=1 if bool(item.get("is_enabled")) else 0
        old=dict(conn.execute("SELECT is_enabled,priority FROM discovery_countries WHERE country=?",(country,)).fetchone())
        if int(old["is_enabled"])!=enabled or old["priority"]!=priority:
            conn.execute("UPDATE discovery_countries SET is_enabled=?,priority=?,updated_at=? WHERE country=?",(enabled,priority,now,country))
            SV.log_change(conn,"discovery_countries",country,"settings",json.dumps(old,sort_keys=True),json.dumps({"is_enabled":enabled,"priority":priority},sort_keys=True),"Discovery Settings",actor); changed+=1
    provider_rows={r["provider_id"]:dict(r) for r in conn.execute("SELECT * FROM discovery_providers")}
    for item in payload.get("providers") or []:
        pid=str(item.get("provider_id") or "").strip()
        if pid not in provider_rows: raise ValueError(f"unknown/mutable provider: {pid}")
        row=provider_rows[pid]
        if row["provider_type"] not in AUTO_PROVIDER_TYPES: raise ValueError(f"provider is not mutable: {pid}")
        enabled=1 if bool(item.get("is_enabled")) else 0
        urls=_public_urls((item.get("config") or {}).get("directory_urls") or [])
        cfg={"directory_urls":urls}; old_cfg=_json(row.get("config_json"),{})
        if int(row["is_enabled"])!=enabled or old_cfg!=cfg:
            conn.execute("UPDATE discovery_providers SET is_enabled=?,config_json=?,updated_at=? WHERE provider_id=?",(enabled,json.dumps(cfg,ensure_ascii=False),now,pid))
            SV.log_change(conn,"discovery_providers",pid,"settings",json.dumps({"is_enabled":row["is_enabled"],"config":old_cfg},sort_keys=True),json.dumps({"is_enabled":enabled,"config":cfg},sort_keys=True),"Discovery Settings",actor); changed+=1
    conn.commit()
    out=get_settings(conn); out["changed"]=changed; return out
