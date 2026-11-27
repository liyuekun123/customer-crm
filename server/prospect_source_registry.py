"""Read-only Source Registry read model for Prospect Discovery.

DS-01A introduced the registry. DS-04 allows explicitly enabled, audited
registry sources to participate in Discovery while source rows themselves
remain source-only and can never become prospects.
"""
from __future__ import annotations

import json
from typing import Any

VERSION = "source-registry-v1"

SOURCE_TYPES = {
    "exhibition",
    "association",
    "public_directory",
    "chamber",
    "government",
    "trade",
}
ACCESS_MODES = {"static_html", "internal_profile", "js_heavy", "manual"}
PRIORITIES = {"high", "normal", "low"}
QUALITY_TIERS = {"A", "B", "C"}
HEALTH_STATES = {"unknown", "healthy", "partial", "blocked", "stale"}


def _json_list(raw: Any) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _item(row) -> dict[str, Any]:
    data = dict(row)
    data["industry_tags"] = _json_list(data.pop("industry_tags_json", "[]"))
    data["product_category_tags"] = _json_list(
        data.pop("product_category_tags_json", "[]")
    )
    data["is_public"] = bool(data.get("is_public"))
    data["is_enabled"] = bool(data.get("is_enabled"))
    data["source_only"] = bool(data.get("source_only"))
    return data


def list_sources(
    conn,
    *,
    source_type: str = "",
    country: str = "",
    crawl_health: str = "",
    enabled: bool | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    where = ["1=1"]
    args: list[Any] = []
    if source_type:
        where.append("source_type=?")
        args.append(source_type)
    if country:
        where.append("country=?")
        args.append(country)
    if crawl_health:
        where.append("crawl_health=?")
        args.append(crawl_health)
    if enabled is not None:
        where.append("is_enabled=?")
        args.append(1 if enabled else 0)
    cap = max(1, min(int(limit or 200), 500))
    rows = conn.execute(
        """SELECT * FROM discovery_source_registry
           WHERE """
        + " AND ".join(where)
        + """ ORDER BY
             CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,
             source_type, country, source_name, id
             LIMIT ?""",
        (*args, cap),
    ).fetchall()
    return [_item(row) for row in rows]


def summary(conn) -> dict[str, Any]:
    total = int(
        conn.execute("SELECT COUNT(*) FROM discovery_source_registry").fetchone()[0]
    )
    enabled = int(
        conn.execute(
            "SELECT COUNT(*) FROM discovery_source_registry WHERE is_enabled=1"
        ).fetchone()[0]
    )
    type_counts = {
        row["source_type"]: int(row["n"] or 0)
        for row in conn.execute(
            """SELECT source_type,COUNT(*) n
               FROM discovery_source_registry GROUP BY source_type ORDER BY source_type"""
        )
    }
    health_counts = {
        row["crawl_health"]: int(row["n"] or 0)
        for row in conn.execute(
            """SELECT crawl_health,COUNT(*) n
               FROM discovery_source_registry GROUP BY crawl_health ORDER BY crawl_health"""
        )
    }
    country_count = int(
        conn.execute(
            """SELECT COUNT(DISTINCT country) FROM discovery_source_registry
               WHERE country IS NOT NULL AND trim(country)<>''"""
        ).fetchone()[0]
    )
    return {
        "total": total,
        "enabled": enabled,
        "disabled": max(0, total - enabled),
        "countries": country_count,
        "by_type": type_counts,
        "by_health": health_counts,
    }


def read_model(conn, **filters) -> dict[str, Any]:
    stats = summary(conn)
    return {
        "version": VERSION,
        "summary": stats,
        "items": list_sources(conn, **filters),
        "read_only_health": True,
        "discovery_consumes_registry": bool(stats.get("enabled")),
        "safety": {
            "source_rows_are_prospects": False,
            "auto_enable": False,
            "auto_discovery_change": False,
            "outbound_side_effects": False,
        },
    }
