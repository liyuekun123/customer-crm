"""P0-2 authoritative supplier-grade index, independent of CRM writer.

The seller product master determines whether a grade may be offered. Active
discovery rule status only determines prospect search eligibility; it NEVER
certifies inventory, quality certificates, manufacturer or contractual stock.
Legacy discovery rows may use a documented ALIAS as their product_code.
"""
from __future__ import annotations
import json,re
import provider_product_identity as IDENTITY

def tokens(value):
    if isinstance(value,(list,tuple)):parts=value
    else:
        try:
            parsed=json.loads(value or "[]")
            parts=parsed if isinstance(parsed,list) else [value]
        except (ValueError,TypeError):
            parts=re.split(r"[,，;；|]+",str(value or ""))
    return list(dict.fromkeys(str(x).strip() for x in parts if str(x).strip()))

def key(value):
    return str(value or "").strip().upper().replace(" ","-")

def catalogue_index(items):
    """Canonical+alias codes map to one SKU; conflicting aliases are errors."""
    mapping={}
    for p in items:
        primary=key(p.get("code"))
        if not primary:continue
        for alias in [primary,*tokens(p.get("aliases"))]:
            token=key(alias)
            if not token:continue
            other=mapping.get(token)
            if other and other!=primary:
                raise ValueError(f"conflicting live catalogue alias {token}: {other} / {primary}")
            mapping[token]=primary
    return mapping

def load(conn,*,limit=1000,repository=None):
    if not 1<=limit<=1000:raise ValueError("invalid product count limit")
    products=repository.master_products(limit) if repository else [dict(row) for row in conn.execute(
        "SELECT * FROM products ORDER BY code LIMIT ?",(limit,)).fetchall()]
    profiles=repository.discovery_products() if repository else [dict(row) for row in conn.execute(
        "SELECT * FROM discovery_products").fetchall()]
    alias_index=catalogue_index(products)
    profile_by_code={key(x["product_code"]):x for x in profiles}
    result=[]
    for p in products:
        canonical=key(p["code"])
        aliases=tokens(p.get("aliases"))
        profile=profile_by_code.get(canonical)
        if not profile:
            for alias in aliases:
                entry=profile_by_code.get(key(alias))
                if entry and alias_index.get(key(entry["product_code"]))==canonical:
                    profile=entry;break
        def list_field(name):
            value=profile.get(name) if profile else None
            try:
                result=json.loads(value or "[]")
                return result if isinstance(result,list) else []
            except (ValueError,TypeError):return []
        result.append({
            "code":p["code"],"name":p.get("name"),
            "category":p.get("category"),"applications":p.get("applications"),
            "cas":p.get("cas"),"aliases":aliases,
            **IDENTITY.facts(p.get("code"),p.get("cas")),
            "source":p.get("source"),"master_listed":True,
            "supplier_capability":True,
            "buyer_current_use_confirmed":False,
            "stock_confirmed":False,"compliance_certified":False,
            "discovery_profile_code":profile["product_code"] if profile else None,
            "discovery_enabled":bool(profile["is_active"]) if profile else False,
            "application_keywords":list_field("application_keywords_json"),
            "buyer_keywords":list_field("buyer_type_keywords_json"),
            "negative_keywords":list_field("negative_keywords_json"),
        })
    return result
