"""HQ-03 structured Purchase/Application evidence and Quality V3 shadow scoring.

The service is deliberately conservative:
- official company pages may create application signals;
- public trade evidence may create purchase signals;
- search snippets are P0 clues only and can never become strong evidence;
- application compatibility may suggest Lanjing product categories, but never claims the company buys them;
- V3 is shadow-only and never changes V2, promotion, customer, task, or outbound state.
"""
from __future__ import annotations

import datetime
import json
import re
from urllib.parse import urlparse

from db import IdGen, now_str
import prospect_trade_evidence as PTE
import prospect_web_search as PWS
import prospect_website_research as PWR

VERSION = "hq03-evidence-v1"
SCORE_VERSION = "quality-v3-shadow-hq03-v1"
GENERATED_PROVENANCE = {"hq03:application:v1", "hq03:purchase:v1"}

PURCHASE_POINTS = {"P3": 30, "P2": 25, "P1": 12, "P0": 0}
VALID_BUYERS = {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}
RELEVANT_CONTACT_ROLES = {"procurement", "supply_chain", "rd", "technical", "product", "management"}

RESIN_PATTERNS = {
    "PVC": (r"\bpvc\b", r"polyvinyl chloride", r"hạt nhựa pvc"),
    "PP": (r"\bpoly\s*propylene\b", r"\bpp\b"),
    "PE": (r"\bpoly\s*ethylene\b", r"\bpe\b", r"\bhdpe\b", r"\bldpe\b", r"\blldpe\b"),
    "ABS": (r"\babs\b",),
    "PC": (r"\bpolycarbonate\b", r"\bpc\b"),
    "PA": (r"\bpolyamide\b", r"\bnylon\b", r"\bpa6\b", r"\bpa66\b"),
    "PET": (r"\bpet\b", r"polyethylene terephthalate"),
}
APPLICATION_PATTERNS = {
    "wire and cable": (r"wire\s*(?:and|&)\s*cable", r"\bcable\b", r"dây cáp điện", r"dây điện"),
    "flame retardant": (r"flame\s*retard", r"fire\s*retard", r"chậm cháy", r"chống cháy"),
    "film": (r"\bfilms?\b", r"màng nhựa", r"mành nhựa"),
    "packaging": (
        r"flexible\s+packaging", r"plastic\s+packaging",
        r"woven\s+(?:sacks?|bags?|fabrics?)", r"\bfibc\b",
        r"laminated\s+(?:bags?|sacks?)",
    ),
    "pipe": (r"\bpipe\b", r"ống nước", r"ống cút"),
    "gasket/seal": (r"\bgasket\b", r"\bseal\b", r"gioăng"),
    "footwear": (r"footwear", r"shoe sole", r"đế giày"),
    "plastic compounding": (r"\bcompound(?:er|ing)?\b", r"plastic compound", r"polymer compound", r"hạt nhựa"),
    "plastic additives": (r"plastic additives?", r"polymer additives?", r"phụ gia nhựa"),
    "outdoor plastics": (r"outdoor plastics?", r"weather resistant", r"uv resistant"),
}
SPECIFIC_APP_TERMS = {
    "PVC", "PP", "PE", "ABS", "PC", "PA", "PET",
    "wire and cable", "flame retardant", "film", "packaging", "pipe",
    "gasket/seal", "footwear", "outdoor plastics",
}
APP_KEYWORD_CANON = {
    "pvc": "PVC",
    "polypropylene": "PP",
    "polyethylene": "PE",
    "abs": "ABS",
    "polycarbonate": "PC",
    "polyester": "PET",
    "wire and cable": "wire and cable",
    "electrical plastics": "wire and cable",
    "film": "film",
    "outdoor plastics": "outdoor plastics",
}
TRADE_HOST_HINTS = ("importyeti.com", "volza.com", "panjiva.com", "importgenius.com", "trademo.com")


def _json(raw, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _host(url: str | None) -> str:
    try:
        return (urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _official_host(candidate: dict) -> str:
    return _host(candidate.get("website")) or str(candidate.get("domain") or "").lower().removeprefix("www.")


def _is_official_url(candidate: dict, url: str | None) -> bool:
    official = _official_host(candidate)
    host = _host(url)
    return bool(official and host and (host == official or host.endswith("." + official)))


def _detect(patterns: dict[str, tuple[str, ...]], text: str) -> list[str]:
    out = []
    for key, regexes in patterns.items():
        if any(re.search(pattern, text, re.I) for pattern in regexes):
            out.append(key)
    return out


def classify_application_text(text: str) -> dict:
    combined = str(text or "")
    resins = _detect(RESIN_PATTERNS, combined)
    applications = _detect(APPLICATION_PATTERNS, combined)
    strength = "strong" if resins and any(a in SPECIFIC_APP_TERMS for a in applications) else (
        "moderate" if resins or applications else "weak"
    )
    return {
        "strength": strength,
        "resins": resins,
        "applications": applications,
        "interpretation": "下游应用证据；可支持 Buyer ICP / Application Ready，不等于采购或进口证明",
    }


def _candidate_products(conn, *, resins: list[str], applications: list[str], buyer_fit: str) -> list[dict]:
    """Return only SKU hypotheses with an explicit resin/application anchor.

    HQ-03 must be stricter than generic Discovery matching.  A broad term such
    as "wire and cable" or "film" can map to many unrelated additive grades,
    so when a resin is known we require the product profile to explicitly name
    that resin.  Application-only signals stay category-level until a formula,
    resin or trade record narrows the grade.
    """
    detected_resins = set(resins)
    rows = []
    for row in conn.execute(
        """SELECT product_code,category,application_keywords_json,buyer_type_keywords_json
           FROM discovery_products WHERE is_active=1 ORDER BY category,product_code"""
    ):
        p = dict(row)
        app_keywords = _json(p.get("application_keywords_json"), [])
        canonical_apps = {
            APP_KEYWORD_CANON.get(str(keyword).strip().lower())
            for keyword in app_keywords
        }
        canonical_apps.discard(None)
        resin_hits = sorted(detected_resins & canonical_apps)
        if not resin_hits:
            continue
        buyer_keywords = " ".join(_json(p.get("buyer_type_keywords_json"), [])).lower()
        buyer_bonus = 1 if buyer_fit in VALID_BUYERS and (
            "compound" in buyer_keywords or "manufacturer" in buyer_keywords or "distributor" in buyer_keywords
        ) else 0
        score = min(10, 6 * len(resin_hits) + buyer_bonus)
        rows.append({
            "product_code": p["product_code"],
            "category": p["category"],
            "fit_score": score,
            "matched_applications": resin_hits,
            "reason": "产品配置明确包含官网已确认树脂；仅为配方适配假设，不代表客户采购或进口该牌号",
            "purchase_proof": False,
        })
    rows.sort(key=lambda x: (-x["fit_score"], x["category"], x["product_code"]))
    per_category = {}
    chosen = []
    for row in rows:
        count = per_category.get(row["category"], 0)
        if count >= 3:
            continue
        chosen.append(row)
        per_category[row["category"]] = count + 1
        if len(chosen) >= 8:
            break
    return chosen


def _category_hypotheses(products: list[dict], applications: list[str]) -> list[str]:
    categories = []
    for product in products:
        category = str(product.get("category") or "").strip()
        if category and category not in categories:
            categories.append(category)
    if "flame retardant" in applications and "Flame Retardant" not in categories:
        categories.append("Flame Retardant")
    return categories


def _official_pages(conn, candidate: dict) -> list[dict]:
    pages = []
    for row in conn.execute(
        """SELECT source_url,source_title,raw_text,confidence,observed_at,created_at
           FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='website_page'
           ORDER BY created_at,id""",
        (candidate["id"],),
    ):
        d = dict(row)
        if _is_official_url(candidate, d.get("source_url")):
            pages.append({
                "url": d.get("source_url"),
                "page_type": d.get("source_title") or "website",
                "text": d.get("raw_text") or "",
                "confidence": float(d.get("confidence") or 0.8),
                "observed_at": d.get("observed_at") or d.get("created_at"),
            })
    return pages


def _research_official(candidate: dict, conn, *, researcher=None) -> tuple[list[dict], list[dict]]:
    pages = _official_pages(conn, candidate)
    errors = []
    if not candidate.get("website"):
        return pages, errors
    research = researcher or PWR.research_website
    products = [dict(r) for r in conn.execute("SELECT * FROM discovery_products WHERE is_active=1")]
    try:
        result = research(candidate["website"], products, max_pages=5)
    except TypeError:
        # Test fakes and older compatible callables may not expose max_pages.
        result = research(candidate["website"], products)
    except Exception as exc:
        errors.append({"stage": "official_website", "error": str(exc)})
        return pages, errors
    errors.extend(result.get("errors") or [])
    seen = {(p["url"], p["text"][:160]) for p in pages}
    for page in result.get("pages") or []:
        item = {
            "url": page.get("url"),
            "page_type": page.get("page_type") or "website",
            "text": page.get("text") or "",
            "confidence": 0.85,
            "observed_at": now_str(),
        }
        key = (item["url"], item["text"][:160])
        if item["text"] and _is_official_url(candidate, item["url"]) and key not in seen:
            pages.append(item)
            seen.add(key)
    return pages, errors


def _search_trade_hints(candidate: dict, *, searcher=None) -> tuple[list[dict], list[dict]]:
    search = searcher or PWS.search
    name = str(candidate.get("company_name") or "").strip()
    country = str(candidate.get("country") or candidate.get("target_country") or "").strip()
    if not name:
        return [], []
    queries = [
        f'"{name}" importer plastic additives {country}'.strip(),
        f'"{name}" PVC additives import buyer {country}'.strip(),
    ]
    hints = []
    errors = []
    seen = set()
    for query in queries:
        try:
            rows = search(query, limit=5)
        except Exception as exc:
            errors.append({"stage": "public_trade_search", "query": query, "error": str(exc)})
            continue
        for row in rows or []:
            url = str(row.get("url") or "")
            host = _host(url)
            text = " ".join([str(row.get("title") or ""), str(row.get("description") or "")]).strip()
            if not url or url in seen:
                continue
            lower = text.lower()
            trade_like = any(marker in host for marker in TRADE_HOST_HINTS) or any(
                term in lower for term in ("importer", "import data", "shipment", "consignee", "buyer")
            )
            if not trade_like:
                continue
            seen.add(url)
            hints.append({
                "query": query,
                "url": url,
                "title": row.get("title"),
                "description": row.get("description"),
                "provider": row.get("provider"),
                "strength": "P0",
                "strong_evidence_allowed": False,
            })
    return hints[:8], errors


def _app_profile(conn, candidate: dict, pages: list[dict]) -> dict:
    combined = "\n".join(str(p.get("text") or "") for p in pages)
    base = classify_application_text(combined)
    resins = base["resins"]
    applications = base["applications"]
    products = _candidate_products(
        conn, resins=resins, applications=applications, buyer_fit=str(candidate.get("buyer_fit") or "")
    )
    categories = _category_hypotheses(products, applications)
    strength = base["strength"]
    excerpts = []
    for page in pages:
        text = " ".join(str(page.get("text") or "").split())
        if not text:
            continue
        low = text.lower()
        if any(x.lower() in low for x in resins + applications):
            excerpts.append({
                "source_url": page.get("url"),
                "page_type": page.get("page_type"),
                "excerpt": text[:600],
            })
        if len(excerpts) >= 4:
            break
    return {
        "strength": strength,
        "resins": resins,
        "applications": applications,
        "category_hypotheses": categories,
        "candidate_products": products,
        "official_page_count": len(pages),
        "official_excerpts": excerpts,
        "interpretation": "应用/配方兼容性证据；可用于判断哪类添加剂值得研究，不等于采购或进口证明",
    }


def _product_specificity(conn, description: str) -> tuple[str, str | None, str | None]:
    import prospect_multisource_v3 as MS
    return MS.product_specificity(conn,description)


def _parse_date(raw: str | None):
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return datetime.datetime.strptime(str(raw), fmt).date()
        except ValueError:
            pass
    return None


def _purchase_profile(conn, candidate: dict, app: dict, search_hints: list[dict]) -> dict:
    import prospect_multisource_v3 as MS
    items = []
    seen_shipments=set()
    today = datetime.date.today()
    for row in conn.execute(
        """SELECT evidence_type,source_url,source_title,raw_text,confidence,metadata_json,observed_at,created_at
           FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN ('importyeti_trade','manual_trade_public')
           ORDER BY created_at,id""",
        (candidate["id"],),
    ):
        ev = dict(row)
        meta = _json(ev.get("metadata_json"), {})
        relation = PTE.normalize_relation(meta.get("relation"))
        description = str(meta.get("product_description") or "")
        v=MS.validated_trade(conn,candidate,ev,today=today)
        specificity, product_code, category=v["specificity"],v["product_code"],v["category"]
        shipment_date=v["shipment_date"]
        dt=_parse_date(shipment_date)
        recent=bool(dt and dt<=today and (today-dt).days<=365)
        china=v["china_loading"]
        buyer=v["purchase_evidence_eligible"]
        duplicate=buyer and v["record_fingerprint"] in seen_shipments
        if buyer:seen_shipments.add(v["record_fingerprint"])
        if duplicate or not buyer:
            level,score="P0",0
        elif specificity=="exact" and recent and china:
            level,score="P3",30
        elif specificity in {"exact","category"}:
            level,score="P2",25
        else:
            level,score="P2",18
        items.append({
            "level": level,
            "purchase_score": score,
            "relation": relation,
            "specificity": specificity,
            "product_code": product_code,
            "category": category,
            "product_description": description or None,
            "shipment_date": shipment_date,
            "source_country": meta.get("source_country"),
            "china_source": china,
            "recent_12m": recent,
            "source_url": ev.get("source_url"),
            "source_type": ev.get("evidence_type"),
            "record_eligible":buyer,"duplicate_shipment":duplicate,
            "record_fingerprint":v["record_fingerprint"],"record_ref":meta.get("record_ref"),
            "validation_reasons":v["reasons"],"current_purchase_proven":False,
            "reason":"同一历史货运记录的补充来源" if duplicate else "历史货运记录（来源由录入者确认，不代表当前采购）" if buyer else "贸易线索未满足来源、主体、日期及产品校验",
        })

    # Official application evidence can support a P1 "why they may need it" signal,
    # but it is explicitly not a shipment/purchase claim.
    if app.get("strength") == "strong" and app.get("category_hypotheses"):
        items.append({
            "level": "P1",
            "purchase_score": 15,
            "relation": "application_implied_need",
            "specificity": "category_application",
            "product_code": None,
            "category": app["category_hypotheses"][0] if len(app.get("category_hypotheses") or []) == 1 else None,
            "product_description": None,
            "shipment_date": None,
            "source_country": None,
            "china_source": False,
            "recent_12m": False,
            "source_url": (app.get("official_excerpts") or [{}])[0].get("source_url"),
            "source_type": "official_website",
            "reason": "官网生产/应用场景与澜晶供应的助剂类别存在潜在应用关联；仅为应用推断，未经客户确认采购、进口或实际配方适配",
        })

    for hint in search_hints:
        items.append({
            "level": "P0",
            "purchase_score": 0,
            "relation": "search_snippet_clue",
            "specificity": "snippet_only",
            "product_code": None,
            "category": None,
            "product_description": hint.get("description"),
            "shipment_date": None,
            "source_country": None,
            "china_source": False,
            "recent_12m": False,
            "source_url": hint.get("url"),
            "source_type": "search_snippet",
            "reason": "搜索摘要仅作为待核查线索；禁止升级为 P1-P3 强证据",
        })
    items.sort(key=lambda x: (-int(x["purchase_score"]), x["level"], str(x.get("source_url") or "")))
    strongest = items[0] if items else {
        "level": "P0", "purchase_score": 0, "relation": "none",
        "reason": "尚无公开采购/进口证据",
    }
    return {
        "level": strongest["level"],
        "purchase_score": int(strongest.get("purchase_score") or 0),
        "strongest": strongest,
        "items": items,
        "has_confirmed_trade_buyer": any(
            x.get("source_type") in PTE.TRADE_TYPES and x.get("record_eligible") and not x.get("duplicate_shipment")
            for x in items
        ),
        "search_snippets_are_weak_only": True,
        "interpretation": "P3/P2 需要公开贸易 buyer/importer 关系；P1 可来自官网强应用需求；P0 不足以证明采购",
    }


def _insert_signal(conn, candidate_id: str, evidence_type: str, source_url: str, title: str,
                   raw_text: str, confidence: float, metadata: dict, provenance: str):
    eid = IdGen(conn, "prospect_evidence", "PEV").next()
    conn.execute(
        """INSERT INTO prospect_evidence(
             id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,
             confidence,metadata_json,provenance,observed_at,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            eid, candidate_id, None, evidence_type, source_url or "https://local.invalid/hq03",
            title, raw_text, confidence, json.dumps(metadata, ensure_ascii=False),
            provenance, now_str(), now_str(),
        ),
    )
    return eid


def persist_profile(conn, candidate: dict, app: dict, purchase: dict) -> dict:
    conn.execute(
        """DELETE FROM prospect_evidence
           WHERE candidate_id=? AND provenance IN ('hq03:application:v1','hq03:purchase:v1')""",
        (candidate["id"],),
    )
    app_url = (app.get("official_excerpts") or [{}])[0].get("source_url") or candidate.get("website") or "https://local.invalid/hq03"
    app_id = _insert_signal(
        conn, candidate["id"], "application_signal", app_url, "HQ-03 Application Evidence",
        "官网应用证据：" + "；".join(
            [f"树脂 {', '.join(app.get('resins') or []) or '未识别'}",
             f"应用 {', '.join(app.get('applications') or []) or '未识别'}",
             f"候选类别 {', '.join(app.get('category_hypotheses') or []) or '无'}"]
        ),
        0.85 if app.get("strength") == "strong" else 0.65,
        app, "hq03:application:v1",
    )
    strongest = purchase.get("strongest") or {}
    purchase_url = strongest.get("source_url") or app_url
    purchase_id = _insert_signal(
        conn, candidate["id"], "purchase_signal", purchase_url, "HQ-03 Purchase Evidence",
        f"{purchase.get('level','P0')} · {strongest.get('reason') or '尚无公开采购/进口证据'}",
        0.9 if purchase.get("level") in {"P2", "P3"} else 0.7 if purchase.get("level") == "P1" else 0.35,
        purchase, "hq03:purchase:v1",
    )
    return {"application_signal_id": app_id, "purchase_signal_id": purchase_id}


def read_profile(conn, candidate_id: str) -> dict:
    out = {
        "version": VERSION,
        "candidate_id": candidate_id,
        "application": None,
        "purchase": None,
        "candidate_products": [],
        "needs_evidence": True,
    }
    for row in conn.execute(
        """SELECT evidence_type,metadata_json,observed_at,created_at
           FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN ('application_signal','purchase_signal')
             AND provenance IN ('hq03:application:v1','hq03:purchase:v1')
           ORDER BY created_at DESC,id DESC""",
        (candidate_id,),
    ):
        d = dict(row)
        meta = _json(d.get("metadata_json"), {})
        if d["evidence_type"] == "application_signal" and out["application"] is None:
            out["application"] = meta
            out["candidate_products"] = meta.get("candidate_products") or []
        elif d["evidence_type"] == "purchase_signal" and out["purchase"] is None:
            out["purchase"] = meta
    app = out["application"] or {}
    purchase = out["purchase"] or {}
    out["application_ready"] = app.get("strength") == "strong"
    out["purchase_verified"] = bool(
        str(purchase.get("level") or "P0") in {"P2", "P3"}
        and purchase.get("has_confirmed_trade_buyer")
    )
    out["needs_purchase_evidence"] = not out["purchase_verified"]
    out["needs_evidence"] = not (out["application_ready"] and out["purchase_verified"])
    return out


def _contact_score(conn, candidate: dict) -> int:
    best = 0
    for row in conn.execute(
        """SELECT role_type,is_gateway,email,phone,whatsapp,linkedin,verification_status
           FROM prospect_contacts WHERE candidate_id=? AND verification_status IN ('accepted','verified')""",
        (candidate["id"],),
    ):
        r = dict(row)
        role = str(r.get("role_type") or "")
        pts = 10 if role in {"procurement", "supply_chain"} else 8 if role in {"rd", "technical"} else 6 if role == "management" else 4 if r.get("is_gateway") else 2
        best = max(best, pts)
    if best == 0 and (candidate.get("email") or candidate.get("phone")):
        best = 2
    return min(best, 10)


def _company_score(conn, candidate: dict, app: dict | None = None) -> int:
    app = app or {}
    score = 0
    if candidate.get("website"):
        score += 4
    official = _official_pages(conn, candidate)
    official_count = max(len(official), int(app.get("official_page_count") or 0))
    if official_count:
        # Website + consistent official application/product pages establish the
        # company/business identity even before those refreshed pages are stored raw.
        score += 2
    if candidate.get("company_type"):
        score += 1
    if candidate.get("country_validation_status") in {"confirmed", "likely"}:
        score += 1
    if app.get("resins") or app.get("applications"):
        score += 1
    if candidate.get("email") or candidate.get("phone"):
        score += 1
    return min(score, 10)


def _timing_score(conn, candidate: dict, purchase: dict) -> int:
    strongest = purchase.get("strongest") or {}
    if strongest.get("recent_12m") and strongest.get("source_type") in PTE.TRADE_TYPES:
        return 5
    # Current exhibition participation is a weak priority signal only.
    current_year = str(datetime.date.today().year)
    for row in conn.execute(
        """SELECT raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='exhibition_directory'""",
        (candidate["id"],),
    ):
        if current_year in str(row["raw_text"] or ""):
            return 1
    return 0


def calculate_v3(conn, candidate_id: str, profile: dict | None = None) -> dict:
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        raise ValueError("prospect not found")
    c = dict(row)
    profile = profile or read_profile(conn, candidate_id)
    app = profile.get("application") or {}
    purchase = profile.get("purchase") or {}
    reasons = []
    signals = []

    fit = str(c.get("buyer_fit") or "unknown")
    icp = 20 if fit in VALID_BUYERS else 8 if fit == "unknown" else 0
    if icp and app.get("strength") == "strong":
        icp = min(25, icp + 5)
    if icp:
        reasons.append(f"Buyer ICP {fit} +{icp}")
        signals.append("icp:" + fit)

    purchase_score = min(30, int(purchase.get("purchase_score") or 0))
    if purchase_score:
        reasons.append(f"Purchase {purchase.get('level') or 'P0'} +{purchase_score}")
        signals.append("purchase:" + str(purchase.get("level") or "P0"))

    matches = [dict(r) for r in conn.execute(
        "SELECT match_type,match_score FROM prospect_product_matches WHERE candidate_id=?", (candidate_id,)
    )]
    if any(m.get("match_type") == "strong" for m in matches):
        product_app = 20
        signals.append("product_application:exact")
    elif matches:
        product_app = 15
        signals.append("product_application:matched")
    elif app.get("strength") == "strong" and app.get("candidate_products"):
        product_app = 15
        signals.append("product_application:strong_application")
    elif app.get("strength") == "moderate":
        product_app = 10
        signals.append("product_application:moderate_application")
    elif app.get("applications") or app.get("resins"):
        product_app = 5
        signals.append("product_application:generic")
    else:
        product_app = 0
    if product_app:
        reasons.append(f"Product/Application +{product_app}")

    contact = _contact_score(conn, c)
    company = _company_score(conn, c, app)
    timing = _timing_score(conn, c, purchase)
    if contact:
        reasons.append(f"Contactability +{contact}")
    if company:
        reasons.append(f"Company quality +{company}")
    if timing:
        reasons.append(f"Timing +{timing}")

    total = icp + purchase_score + product_app + contact + company + timing
    hard_cap = None
    strong_core = bool(
        (fit in VALID_BUYERS and app.get("strength") == "strong")
        or purchase_score >= 12
        or any(m.get("match_type") == "strong" for m in matches)
    )
    if fit == "supplier_peer" and not (purchase.get("has_confirmed_trade_buyer")):
        hard_cap = 39
    if c.get("country_validation_status") == "mismatch":
        hard_cap = min(hard_cap or 29, 29)
    if not strong_core:
        hard_cap = min(hard_cap or 49, 49)
    official_exists = bool(_official_pages(conn, c)) or int(app.get("official_page_count") or 0) > 0
    trade_strong = str(purchase.get("level") or "P0") in {"P2", "P3"}
    if not official_exists and not trade_strong:
        hard_cap = min(hard_cap or 49, 49)
    if hard_cap is not None:
        total = min(total, hard_cap)
        reasons.append(f"hard cap {hard_cap}")
        signals.append("hard_cap")
    total = max(0, min(100, int(total)))
    grade = "A" if total >= 80 else "B" if total >= 65 else "C" if total >= 50 else "D"
    return {
        "candidate_id": candidate_id,
        "score_version": SCORE_VERSION,
        "icp_score": icp,
        "purchase_score": purchase_score,
        "product_application_score": product_app,
        "contactability_score": contact,
        "company_quality_score": company,
        "timing_score": timing,
        "total_score": total,
        "grade": grade,
        "hard_cap": hard_cap,
        "reason": reasons,
        "signals": signals,
        "calculated_at": now_str(),
        "shadow_only": True,
        "changes_v2": False,
        "changes_promotion": False,
    }


def persist_v3(conn, score: dict) -> dict:
    conn.execute(
        """INSERT INTO prospect_quality_scores(
             candidate_id,score_version,icp_score,purchase_score,product_application_score,
             contactability_score,company_quality_score,timing_score,total_score,grade,hard_cap,
             reason_json,signal_json,calculated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(candidate_id) DO UPDATE SET
             score_version=excluded.score_version,icp_score=excluded.icp_score,
             purchase_score=excluded.purchase_score,product_application_score=excluded.product_application_score,
             contactability_score=excluded.contactability_score,company_quality_score=excluded.company_quality_score,
             timing_score=excluded.timing_score,total_score=excluded.total_score,grade=excluded.grade,
             hard_cap=excluded.hard_cap,reason_json=excluded.reason_json,signal_json=excluded.signal_json,
             calculated_at=excluded.calculated_at""",
        (
            score["candidate_id"], score["score_version"], score["icp_score"], score["purchase_score"],
            score["product_application_score"], score["contactability_score"],
            score["company_quality_score"], score["timing_score"], score["total_score"], score["grade"],
            score["hard_cap"], json.dumps(score["reason"], ensure_ascii=False),
            json.dumps(score["signals"], ensure_ascii=False), score["calculated_at"],
        ),
    )
    return score


def get_v3(conn, candidate_id: str, *, recalculate_if_missing: bool = False):
    row = conn.execute("SELECT * FROM prospect_quality_scores WHERE candidate_id=?", (candidate_id,)).fetchone()
    if not row:
        if not recalculate_if_missing:
            return None
        return persist_v3(conn, calculate_v3(conn, candidate_id))
    d = dict(row)
    d["reason"] = _json(d.pop("reason_json"), [])
    d["signals"] = _json(d.pop("signal_json"), [])
    d["shadow_only"] = True
    d["changes_v2"] = False
    d["changes_promotion"] = False
    return d


def persist_purchase_only(conn, candidate: dict, app: dict, purchase: dict) -> str:
    conn.execute(
        """DELETE FROM prospect_evidence
           WHERE candidate_id=? AND provenance='hq03:purchase:v1'""",
        (candidate["id"],),
    )
    strongest = purchase.get("strongest") or {}
    fallback_url = (app.get("official_excerpts") or [{}])[0].get("source_url") or candidate.get("website") or "https://local.invalid/hq03"
    purchase_url = strongest.get("source_url") or fallback_url
    return _insert_signal(
        conn, candidate["id"], "purchase_signal", purchase_url, "HQ-03 Purchase Evidence",
        f"{purchase.get('level','P0')} · {strongest.get('reason') or '尚无公开采购/进口证据'}",
        0.9 if purchase.get("level") in {"P2", "P3"} else 0.7 if purchase.get("level") == "P1" else 0.35,
        purchase, "hq03:purchase:v1",
    )


def research_trade_only(conn, candidate_id: str, *, searcher=None) -> dict:
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        raise ValueError("prospect not found")
    candidate = dict(row)
    profile = read_profile(conn, candidate_id)
    app = profile.get("application") or {}
    if not app or app.get("strength") not in {"strong", "moderate"}:
        return {
            "ok": True,
            "status": "skipped",
            "candidate_id": candidate_id,
            "reason": "application_evidence_required",
            "profile": profile,
            "v3_score": get_v3(conn, candidate_id, recalculate_if_missing=False),
            "research": {"search_hint_count": 0, "search_errors": []},
        }
    before = {
        "discovery_status": candidate.get("discovery_status"),
        "total_score": candidate.get("total_score"),
        "crm_customer_id": candidate.get("crm_customer_id"),
    }
    search_hints, search_errors = _search_trade_hints(candidate, searcher=searcher)
    purchase = _purchase_profile(conn, candidate, app, search_hints)
    purchase_id = persist_purchase_only(conn, candidate, app, purchase)
    profile = read_profile(conn, candidate_id)
    v3 = persist_v3(conn, calculate_v3(conn, candidate_id, profile))
    conn.commit()
    after = dict(conn.execute(
        "SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id=?",
        (candidate_id,),
    ).fetchone())
    return {
        "ok": True,
        "status": "completed",
        "candidate_id": candidate_id,
        "profile": profile,
        "v3_score": v3,
        "signal_ids": {"purchase_signal_id": purchase_id},
        "research": {"search_hint_count": len(search_hints), "search_errors": search_errors},
        "safety": {
            "v2_unchanged": int(after.get("total_score") or 0) == int(before.get("total_score") or 0),
            "status_unchanged": after.get("discovery_status") == before.get("discovery_status"),
            "promotion_unchanged": after.get("crm_customer_id") == before.get("crm_customer_id"),
            "creates_customer": False,
            "creates_outbox": False,
            "auto_promote": False,
        },
    }


def research_candidate(conn, candidate_id: str, *, researcher=None, searcher=None) -> dict:
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        raise ValueError("prospect not found")
    candidate = dict(row)
    before = {
        "discovery_status": candidate.get("discovery_status"),
        "total_score": candidate.get("total_score"),
        "crm_customer_id": candidate.get("crm_customer_id"),
    }

    pages, website_errors = _research_official(candidate, conn, researcher=researcher)
    app = _app_profile(conn, candidate, pages)
    search_hints, search_errors = _search_trade_hints(candidate, searcher=searcher)
    purchase = _purchase_profile(conn, candidate, app, search_hints)
    ids = persist_profile(conn, candidate, app, purchase)
    profile = read_profile(conn, candidate_id)
    v3 = persist_v3(conn, calculate_v3(conn, candidate_id, profile))
    conn.commit()

    after_row = dict(conn.execute(
        "SELECT discovery_status,total_score,crm_customer_id FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone())
    safety = {
        "v2_unchanged": int(after_row.get("total_score") or 0) == int(before.get("total_score") or 0),
        "status_unchanged": after_row.get("discovery_status") == before.get("discovery_status"),
        "promotion_unchanged": after_row.get("crm_customer_id") == before.get("crm_customer_id"),
        "creates_customer": False,
        "creates_outbox": False,
        "auto_promote": False,
    }
    return {
        "ok": True,
        "version": VERSION,
        "candidate_id": candidate_id,
        "profile": profile,
        "v3_score": v3,
        "signal_ids": ids,
        "research": {
            "official_pages": len(pages),
            "search_hint_count": len(search_hints),
            "website_errors": website_errors,
            "search_errors": search_errors,
        },
        "safety": safety,
    }
