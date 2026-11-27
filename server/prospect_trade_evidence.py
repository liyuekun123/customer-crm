"""Normalization and deterministic scoring signals for manually entered public trade evidence."""
from __future__ import annotations
from datetime import date, datetime
from urllib.parse import urlparse

TRADE_TYPES={"importyeti_trade","manual_trade_public"}
BUYER_RELATIONS={"buyer","importer","consignee","buyer_importer"}
SUPPLIER_RELATIONS={"supplier","exporter","shipper","supplier_exporter"}
CHINA_ALIASES={"china","cn","prc","people's republic of china","p.r. china"}


def normalize_relation(value: str | None) -> str | None:
    raw=" ".join(str(value or "").lower().replace("/"," ").replace("-"," ").split())
    if raw in {"buyer importer","importer buyer"}: return "buyer_importer"
    if raw in {"supplier exporter","exporter supplier"}: return "supplier_exporter"
    if raw in BUYER_RELATIONS|SUPPLIER_RELATIONS: return raw
    return None


def normalize_trade_payload(payload: dict) -> tuple[str, dict, list[str]]:
    url=str(payload.get("source_url") or "").strip(); host=(urlparse(url).hostname or "").lower().removeprefix("www.")
    requested=str(payload.get("evidence_type") or "manual_public_source").strip()
    warnings=[]
    evidence_type=requested
    if requested=="importyeti_trade" and not (host=="importyeti.com" or host.endswith(".importyeti.com")):
        evidence_type="manual_trade_public"; warnings.append("source domain is not ImportYeti; stored as manual_trade_public")
    relation=normalize_relation(payload.get("relation"))
    if payload.get("relation") and not relation: warnings.append("unrecognized buyer/supplier relation; stored without trade-role score")
    meta={
      "relation":relation,
      "counterparty":str(payload.get("counterparty") or "").strip() or None,
      "product_description":str(payload.get("product_description") or "").strip() or None,
      "shipment_date":str(payload.get("shipment_date") or "").strip() or None,
      "source_country":str(payload.get("source_country") or "").strip() or None,
      "notes":str(payload.get("notes") or "").strip() or None,
      "manual_entry":True,
      "source_host":host or None,
    }
    for key in ("access_basis","record_ref","buyer_name","buyer_domain","direction","loading_port","loading_country",
                "destination_country","quantity","quantity_unit","hs_code"):
        meta[key]=str(payload.get(key) or "").strip() or None
    meta["access_authorized"]=payload.get("access_authorized") is True
    return evidence_type,meta,warnings


def _parse_date(raw: str | None):
    if not raw:return None
    for fmt in ("%Y-%m-%d","%Y-%m","%Y"):
        try:return datetime.strptime(raw,fmt).date()
        except ValueError:pass
    return None


def score_trade_evidence(rows: list[dict], today: date | None=None) -> dict:
    today=today or date.today(); trade=0; china=0; freshness=0; reasons=[]; signals=[]
    for row in rows:
        et=row.get("evidence_type")
        if et not in TRADE_TYPES: continue
        meta=row.get("metadata") or {}; relation=normalize_relation(meta.get("relation")); product=str(meta.get("product_description") or "").strip()
        verified=row.get("v3_record") or {}
        if not verified.get("purchase_evidence_eligible"):continue
        if relation in BUYER_RELATIONS and product:
            trade=max(trade,15); signals.append("trade:buyer_product"); reasons.append("public trade evidence shows buyer/importer relation +15")
        elif relation in BUYER_RELATIONS:
            trade=max(trade,8); signals.append("trade:buyer_relation"); reasons.append("public trade evidence shows buyer/importer relation without product detail +8")
        elif relation in SUPPLIER_RELATIONS and product:
            trade=max(trade,4); signals.append("trade:supplier_only"); reasons.append("supplier/exporter-only trade evidence +4")
        country=str(meta.get("source_country") or "").strip().lower()
        if relation in BUYER_RELATIONS and product and verified.get("china_loading"):
            china=max(china,10); signals.append("china_source:explicit_trade"); reasons.append("explicit China source + buyer/product trade evidence +10")
        d=_parse_date(verified.get("shipment_date"))
        if d and d<=today:
            days=(today-d).days
            pts=5 if days<=365 else 3 if days<=1095 else 1
            freshness=max(freshness,pts); signals.append("freshness:dated_trade_evidence"); reasons.append(f"dated trade evidence freshness +{pts}")
    # stable order / no duplicate repeated evidence reasons
    return {"trade_bonus":trade,"china_source_score":china,"freshness_score":freshness,
            "reasons":list(dict.fromkeys(reasons)),"signals":list(dict.fromkeys(signals))}
