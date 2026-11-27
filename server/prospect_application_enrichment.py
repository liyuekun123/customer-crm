"""HQ-03 bounded official-site Application Evidence enrichment.

This sidecar is evidence-only. It may persist HQ-03 application/purchase-P1
signals and refresh V3 shadow scoring, but never promotes or creates outbound.
"""
from __future__ import annotations

import datetime

from db import get_conn
import prospect_purchase_application_evidence as HPE

VERSION = "hq03-application-enrichment-v1"
MAX_BATCH = 3
RECHECK_DAYS = 14
VALID_BUYERS = ("target_buyer","distributor_buyer","mixed_peer_buyer")


def _date(raw):
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(str(raw).replace("Z","+00:00")).date()
    except ValueError:
        try:
            return datetime.date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None


def _last_attempt(conn, candidate_id: str):
    row = conn.execute(
        """SELECT observed_at,created_at FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='application_signal'
             AND provenance='hq03:application:v1'
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (candidate_id,),
    ).fetchone()
    return dict(row) if row else None


def queue(conn, limit: int = 50, *, exclude_candidate_ids=None) -> dict:
    import prospect_inventory_v3 as INV
    limit = max(1, min(int(limit or 50), 200))
    excluded=set(exclude_candidate_ids or ())
    _,duplicates=INV.canonical(conn)
    attempted=INV.sidecar_history(conn,"application_enrichment")
    rows = [dict(r) for r in conn.execute(
        """SELECT pc.id,pc.company_name,pc.country,pc.website,pc.domain,pc.buyer_fit,
                  pc.discovery_status,pc.review_priority,pqs.grade,pqs.total_score
           FROM prospect_candidates pc
           LEFT JOIN prospect_quality_scores pqs ON pqs.candidate_id=pc.id
           WHERE pc.crm_customer_id IS NULL
             AND pc.discovery_status NOT IN ('rejected','promoted_to_crm')
             AND NOT EXISTS(SELECT 1 FROM discovery_runs dr WHERE dr.id=pc.discovery_run_id AND dr.created_by='lookalike_pilot')
             AND pc.country_validation_status<>'mismatch'
             AND pc.buyer_fit IN ('target_buyer','distributor_buyer','mixed_peer_buyer')
             AND trim(COALESCE(pc.website,''))<>''
           ORDER BY CASE WHEN EXISTS(
                        SELECT 1 FROM prospect_evidence pe
                        WHERE pe.candidate_id=pc.id
                          AND pe.evidence_type='candidate_signal'
                          AND pe.source_title='Audited Source Buyer ICP'
                      ) THEN 0 ELSE 1 END,
                    CASE WHEN EXISTS(
                        SELECT 1 FROM prospect_evidence pe
                        WHERE pe.candidate_id=pc.id
                          AND pe.evidence_type='candidate_signal'
                          AND pe.source_title='Audited Source Buyer ICP'
                      ) THEN pc.created_at END DESC,
                    CASE pqs.grade WHEN 'A' THEN 0 WHEN 'B' THEN 1 WHEN 'C' THEN 2 ELSE 3 END,
                    COALESCE(pqs.total_score,0) DESC, pc.review_priority DESC, pc.id
           LIMIT 500"""
    )]
    items = []
    today = datetime.date.today()
    for row in rows:
        cid=row["id"]
        if cid in excluded or cid in duplicates:continue
        candidate=dict(conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone())
        if candidate.get("discovery_status")=="on_hold" and not str(candidate.get("contact_research_outcome") or "").strip():
            continue
        fp=INV.material(conn,candidate)["fingerprint"]
        if (cid,fp) in attempted:continue
        profile = HPE.read_profile(conn, row["id"])
        if profile.get("application_ready"):
            continue
        last = _last_attempt(conn, row["id"])
        last_date = _date((last or {}).get("observed_at") or (last or {}).get("created_at"))
        age_days = (today - last_date).days if last_date else None
        if age_days is not None and age_days < RECHECK_DAYS:
            continue
        if last and not INV.new_evidence_since(conn,candidate,last.get("observed_at") or last.get("created_at")):
            continue
        items.append({
            **row,
            "inventory_fingerprint":fp,
            "application_strength": ((profile.get("application") or {}).get("strength") or "none"),
            "needs_application_evidence": True,
            "last_attempt_at": (last or {}).get("observed_at") or (last or {}).get("created_at"),
            "recheck_age_days": age_days,
        })
        if len(items) >= limit:
            break
    return {
        "version": VERSION,
        "count": len(items),
        "items": items,
        "rules": {"max_batch": MAX_BATCH, "official_site_only": True, "recheck_days": RECHECK_DAYS},
        "safety": {
            "evidence_only": True,
            "v3_shadow_only": True,
            "creates_customer": False,
            "creates_task": False,
            "creates_outbox": False,
            "auto_promote": False,
        },
    }


def run_batch(limit: int = 2, *, researcher=None, exclude_candidate_ids=None) -> dict:
    limit = max(1, min(int(limit or 2), MAX_BATCH))
    conn = get_conn()
    try:
        picked = queue(conn, limit=limit,exclude_candidate_ids=exclude_candidate_ids)["items"]
        before = {
            t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in ("customers","tasks","email_outbox","whatsapp_outbox")
        }
        results = []
        for item in picked:
            try:
                out = HPE.research_candidate(
                    conn, item["id"], researcher=researcher,
                    searcher=lambda *_a, **_k: [],
                )
                profile = out.get("profile") or {}
                app = profile.get("application") or {}
                purchase = profile.get("purchase") or {}
                results.append({
                    "candidate_id": item["id"],
                    "inventory_fingerprint":item["inventory_fingerprint"],
                    "company_name": item["company_name"],
                    "status": "completed",
                    "application_ready": bool(profile.get("application_ready")),
                    "application_strength": app.get("strength"),
                    "resins": app.get("resins") or [],
                    "applications": app.get("applications") or [],
                    "purchase_level": purchase.get("level") or "P0",
                    "purchase_verified": bool(profile.get("purchase_verified")),
                    "v3_score": (out.get("v3_score") or {}).get("total_score"),
                    "v3_grade": (out.get("v3_score") or {}).get("grade"),
                })
            except Exception as exc:
                results.append({
                    "candidate_id": item["id"],
                    "inventory_fingerprint":item["inventory_fingerprint"],
                    "company_name": item["company_name"],
                    "status": "error",
                    "error": str(exc),
                })
        after = {
            t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in before
        }
        return {
            "version": VERSION,
            "selected": len(picked),
            "completed": sum(1 for x in results if x.get("status") == "completed"),
            "application_ready": sum(1 for x in results if x.get("application_ready")),
            "purchase_verified": sum(1 for x in results if x.get("purchase_verified")),
            "errors": sum(1 for x in results if x.get("status") == "error"),
            "results": results,
            "safety": {
                "business_counts_unchanged": before == after,
                "before": before,
                "after": after,
                "creates_customer": False,
                "creates_task": False,
                "creates_outbox": False,
                "auto_promote": False,
            },
        }
    finally:
        conn.close()
