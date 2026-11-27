"""Distinguish add-on product family labels from *specific* technical grades.

A model's focus_products may contain ordinary category names in Chinese
or English. Those are not codes, but only already authorized families can be
accepted. Exact-grade authority stays in the independent code/body gates.
"""
from __future__ import annotations

VERSION="first-touch-focus-family-v1"

_ALIASES={
    "紫外线吸收剂":"uv_absorber",
    "uv absorbers":"uv_absorber",
    "uv absorber":"uv_absorber",
    "uv absorbing additives":"uv_absorber",
    "uv_absorber":"uv_absorber",
    "抗氧剂":"antioxidant",
    "抗氧化剂":"antioxidant",
    "antioxidant":"antioxidant",
    "antioxidants":"antioxidant",
    "抗氧化添加剂":"antioxidant",
    "antioxidant additive":"antioxidant",
    "受阻胺光稳定剂":"hals",
    "hals":"hals",
    "hindered amine light stabilizers":"hals",
    "hindered amine light stabilizer":"hals",
    "阻燃剂":"flame_retardant",
    "flame retardant":"flame_retardant",
    "flame retardants":"flame_retardant",
    "flame_retardant":"flame_retardant",
    "橡胶防老剂":"rubber_additive",
    "rubber additives":"rubber_additive",
    "rubber additive":"rubber_additive",
    "rubber_additive":"rubber_additive",
}

def normalized_family(value):
    key=" ".join(str(value or "").strip().casefold().split())
    return _ALIASES.get(key)

def rejected_focus_entries(values, *, authorized_codes, authorized_families):
    """Any unrecognized label OR unauthorized grade is rejected.

    A family is accepted only when it is explicitly permitted in the
    evidence-based family set, NOT merely because it is in our catalogue.
    """
    sku={str(x or "").strip().upper() for x in (authorized_codes or ())}
    families={str(x or "").strip().casefold() for x in
              (authorized_families or ())}
    failures=[]
    for raw in values or []:
        label=str(raw or "").strip()
        if label.upper() in sku:
            continue
        family=normalized_family(label)
        if family is not None and family in families:
            continue
        failures.append(label[:80])
    return failures
