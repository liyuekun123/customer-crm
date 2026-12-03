"""Distinguish add-on product family labels from *specific* technical grades.

A model's focus_products may contain ordinary category names in Chinese
or English. Those are not codes, but only already authorized families can be
accepted. Exact-grade authority stays in the independent code/body gates.
"""
from __future__ import annotations

import re

VERSION="first-touch-focus-family-v2"

_SKU_CODE_RE = re.compile(
    r"^(?:(?:AO|UV|HALS|FR)[- ]?[A-Z0-9]+|\d{3,5}[A-Z0-9-]*|[0-9]+[A-Z]{2,}[A-Z0-9-]*)$",
    re.I,
)

_ALIASES={
    "紫外线吸收剂":"uv_absorber",
    "uv absorbers":"uv_absorber",
    "uv absorber":"uv_absorber",
    "uv absorbing additives":"uv_absorber",
    "uv stabilizer":"uv_absorber",
    "uv stabilizers":"uv_absorber",
    "uv_absorber":"uv_absorber",
    "抗氧剂":"antioxidant",
    "抗氧化剂":"antioxidant",
    "antioxidant":"antioxidant",
    "antioxidants":"antioxidant",
    "抗氧化添加剂":"antioxidant",
    "antioxidant additive":"antioxidant",
    "antioxidant additives":"antioxidant",
    "受阻胺光稳定剂":"hals",
    "光稳定剂":"hals",
    "hals":"hals",
    "light stabilizer":"hals",
    "light stabilizers":"hals",
    "hindered amine light stabilizers":"hals",
    "hindered amine light stabilizer":"hals",
    "阻燃剂":"flame_retardant",
    "无卤阻燃剂":"flame_retardant",
    "flame retardant":"flame_retardant",
    "flame retardants":"flame_retardant",
    "flame_retardant":"flame_retardant",
    "橡胶防老剂":"rubber_additive",
    "rubber additives":"rubber_additive",
    "rubber additive":"rubber_additive",
    "rubber_additive":"rubber_additive",
    "荧光增白剂":"optical_brightener",
    "增白剂":"optical_brightener",
    "optical brightener":"optical_brightener",
    "optical brighteners":"optical_brightener",
    "fluorescent brightener":"optical_brightener",
    "fluorescent brighteners":"optical_brightener",
    "成核剂":"nucleating_agent",
    "nucleating agent":"nucleating_agent",
    "nucleating agents":"nucleating_agent",
    "塑料助剂":"polymer_additive",
    "聚合物添加剂":"polymer_additive",
    "polymer additive":"polymer_additive",
    "polymer additives":"polymer_additive",
    "plastic additive":"polymer_additive",
    "plastic additives":"polymer_additive",
    "热稳定剂":"heat_stabilizer",
    "heat stabilizer":"heat_stabilizer",
    "heat stabilizers":"heat_stabilizer",
}

def normalized_family(value):
    key=" ".join(str(value or "").strip().casefold().split())
    return _ALIASES.get(key)

def rejected_focus_entries(values, *, authorized_codes, authorized_families):
    """Reject only unauthorized explicit SKU codes; allow valid product family names."""
    sku={str(x or "").strip().upper() for x in (authorized_codes or ())}
    sku_norm={s.replace(" ","-") for s in sku} | {s.replace("-","").replace(" ","") for s in sku}
    failures=[]
    for raw in values or []:
        label=str(raw or "").strip()
        if not label:
            continue
        up=label.upper()
        if up in sku or up.replace(" ","-") in sku_norm or up.replace("-","").replace(" ","") in sku_norm:
            continue
        if normalized_family(label) is not None:
            continue
        # Only reject explicit SKU-like codes that are not in the authorized catalog.
        if _SKU_CODE_RE.match(label):
            failures.append(label[:80])
    return failures
