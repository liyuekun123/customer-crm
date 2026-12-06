"""Auditable, idempotent continuity reconciliation for:
- R5: Confirmed same-operating-entity duplicate candidates already present in formal CRM
- P0-E: Historical promoted customers missing initial research tasks or MX verification

Strict safety invariants:
- Never merge similar company names or different-country group subsidiaries.
- Never count archived duplicates as new promotions, never overwrite existing CRM
  customer fields/owner/progress, and never create duplicate tasks or outbox rows.
- Never approve, schedule, send, unhold on_hold prospects, or reset research budgets.
"""
from __future__ import annotations

import json
import re
import emailcheck as EC
import prospect_first_touch_v3 as FT
import prospect_inventory_v3 as INV
import prospect_post_promotion_v3 as POST
import prospect_procurement_first_v3 as STAGE
import prospect_product_readiness_v3 as PRODUCT
import prospect_promotion_service as PPS
import prospect_research_v2_worker as V2
import services as SV
from db import IdGen, now_str
from importers import common as C


_GENERIC_ENTITY_TOKENS = frozenset({
    "co", "ltd", "limited", "inc", "corp", "corporation", "gmbh", "kg", "ag",
    "srl", "spa", "sa", "sas", "sl", "bv", "nv", "oy", "ab", "as", "lda",
    "pvt", "pte", "sdn", "bhd", "jsc", "llc", "llp", "sp", "zoo", "spzoo",
    "plastic", "plastics", "polymer", "polymers", "masterbatch", "masterbatches",
    "compound", "compounds", "additive", "additives", "chemical", "chemicals",
    "color", "colour", "colors", "colours", "industry", "industries", "industrial",
    "manufacturing", "manufacturer", "producer", "producent", "factory", "group",
    "company", "international", "global", "trading", "supply", "solutions",
    "technology", "technologies", "materials", "products", "home", "page",
    "vietnam", "viet", "nam", "india", "germany", "italy", "poland", "spain",
    "portugal", "malaysia", "brazil", "china", "korea", "singapore", "uk", "uae",
})


def _brand_tokens(text: str | None) -> set[str]:
    raw = str(text or "").casefold()
    toks = {t for t in re.findall(r"[a-z0-9]{3,}", raw) if t not in _GENERIC_ENTITY_TOKENS}
    return toks


def _phone_tail8(raw: str | None) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits[-8:] if len(digits) >= 8 else ""


def _same_root_domain(d1: str | None, d2: str | None) -> bool:
    h1 = PRODUCT.host(d1)
    h2 = PRODUCT.host(d2)
    if not h1 or not h2:
        return False
    return h1 == h2 or h1.endswith("." + h2) or h2.endswith("." + h1)


def _same_operating_entity(conn, candidate: dict, customer: dict) -> tuple[bool, str]:
    """Require strict same root domain AND same normalized country AND at least
    one independent corroborating entity signal (shared official email, shared
    phone digits, or shared distinctive brand/company name token) so shared
    group domains or different legal entities are never conflated.
    """
    if customer.get("merged_into"):
        return False, "customer_merged_into_other"
    cand_dom = candidate.get("domain") or candidate.get("website")
    cust_dom = customer.get("domain")
    if not _same_root_domain(cand_dom, cust_dom):
        return False, "domain_not_confirmed_same_root"
    cand_country = str(C.normalize_country(candidate.get("country") or candidate.get("target_country")) or "").strip()
    cust_country = str(C.normalize_country(customer.get("country")) or "").strip()
    if not cand_country or not cust_country:
        return False, "country_missing_on_entity"
    if cand_country != cust_country:
        return False, f"different_country_entity:{cand_country}!={cust_country}"

    # Independent entity corroboration beyond domain + country
    corroborations: list[str] = []
    cand_emails = {str(candidate.get("email") or "").strip().lower()} - {""}
    cand_phones = {_phone_tail8(candidate.get("phone"))} - {""}
    for pc in conn.execute("SELECT email, phone FROM prospect_contacts WHERE candidate_id=?", (candidate["id"],)):
        if pc["email"]:
            cand_emails.add(str(pc["email"]).strip().lower())
        pt = _phone_tail8(pc["phone"])
        if pt:
            cand_phones.add(pt)
    cust_emails = set()
    cust_phones = set()
    for ct in conn.execute("SELECT email, phone FROM contacts WHERE customer_id=?", (customer["id"],)):
        if ct["email"]:
            cust_emails.add(str(ct["email"]).strip().lower())
        pt = _phone_tail8(ct["phone"])
        if pt:
            cust_phones.add(pt)
    if cand_emails & cust_emails:
        corroborations.append("shared_email")
    if cand_phones & cust_phones:
        corroborations.append("shared_phone")

    cand_tokens = _brand_tokens(candidate.get("company_name"))
    cust_tokens = _brand_tokens(customer.get("name"))
    if cand_tokens & cust_tokens:
        corroborations.append("brand_name_overlap")
    else:
        # Domain SLD brand label corroboration when scraped title is generic
        # (e.g. "Masterbatches, Masterbatch" on cromex.com.br <-> "Cromex S/A")
        sld = PRODUCT.host(cand_dom).split(".")[0]
        if len(sld) >= 4 and sld not in _GENERIC_ENTITY_TOKENS:
            cust_flat = re.sub(r"[^a-z0-9]+", "", str(customer.get("name") or "").casefold())
            if sld in cust_flat:
                corroborations.append("domain_brand_in_customer_name")

    if not corroborations:
        return False, "insufficient_entity_corroboration_beyond_domain_country"
    return True, f"same_entity:{PRODUCT.host(cand_dom)}:{cand_country}:{'+'.join(corroborations)}"


def audit_duplicate_candidates(conn, *, candidate_ids: list[str] | None = None) -> dict:
    """Read-only classification of active candidates matching an existing CRM customer."""
    if candidate_ids:
        ph = ",".join("?" for _ in candidate_ids)
        rows = [dict(r) for r in conn.execute(
            f"SELECT * FROM prospect_candidates WHERE id IN ({ph}) AND discovery_status IN ('discovered','qualified') ORDER BY id",
            tuple(candidate_ids),
        )]
    else:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM prospect_candidates WHERE discovery_status IN ('discovered','qualified') ORDER BY id"
        )]
    confirmed = []
    skipped = []
    for cand in rows:
        domain = C.extract_domain(cand.get("domain") or cand.get("website"))
        dup_cid = C.find_customer(
            conn,
            name=cand.get("company_name"),
            domain=domain,
            email=cand.get("email"),
            phone=cand.get("phone"),
        )
        if not dup_cid:
            continue
        cust_row = conn.execute(
            "SELECT id, name, country, domain, status, owner_user_id, excluded, merged_into FROM customers WHERE id=?",
            (dup_cid,),
        ).fetchone()
        if not cust_row:
            continue
        cust = dict(cust_row)
        ok, reason = _same_operating_entity(conn, cand, cust)
        entry = {
            "candidate_id": cand["id"],
            "candidate_name": cand.get("company_name"),
            "candidate_domain": PRODUCT.host(cand.get("domain") or cand.get("website")),
            "candidate_country": cand.get("country") or cand.get("target_country"),
            "customer_id": cust["id"],
            "customer_name": cust.get("name"),
            "customer_domain": PRODUCT.host(cust.get("domain")),
            "customer_country": cust.get("country"),
            "customer_status": cust.get("status"),
            "reason": reason,
        }
        if ok:
            confirmed.append(entry)
        else:
            skipped.append(entry)
    return {"confirmed": confirmed, "skipped": skipped, "confirmed_count": len(confirmed), "skipped_count": len(skipped)}


def reconcile_confirmed_duplicates(conn, *, apply: bool = False, candidate_ids: list[str] | None = None) -> dict:
    """Idempotently archive confirmed same-operating-entity duplicates without
    counting them as promotions or modifying the existing formal CRM customer."""
    audit = audit_duplicate_candidates(conn, candidate_ids=candidate_ids)
    archived = []
    if apply:
        stamp = now_str()
        for item in audit["confirmed"]:
            pid = item["candidate_id"]
            cid = item["customer_id"]
            cur = conn.execute(
                "SELECT discovery_status, crm_customer_id, hold_reason FROM prospect_candidates WHERE id=?",
                (pid,),
            ).fetchone()
            if not cur or cur["discovery_status"] not in ("discovered", "qualified"):
                continue
            before = dict(cur)
            note = f"R5同主体去重归档：已存在正式CRM客户 {cid}（{item['reason']}）；不计为新晋升、不覆盖原客户记录。"
            conn.execute(
                """UPDATE prospect_candidates
                   SET discovery_status='rejected',
                       crm_customer_id=COALESCE(crm_customer_id, ?),
                       hold_reason=?,
                       updated_at=?
                   WHERE id=? AND discovery_status IN ('discovered','qualified')""",
                (cid, note, stamp, pid),
            )
            after = dict(conn.execute(
                "SELECT discovery_status, crm_customer_id, hold_reason FROM prospect_candidates WHERE id=?",
                (pid,),
            ).fetchone())
            SV.log_changes(
                conn, "prospect_candidates", pid, before, after,
                reason=note, actor="r5_duplicate_reconcile",
            )
            archived.append({"candidate_id": pid, "customer_id": cid, "reason": item["reason"]})
    return {
        "apply": bool(apply),
        "confirmed_count": audit["confirmed_count"],
        "skipped_count": audit["skipped_count"],
        "archived_count": len(archived),
        "archived": archived,
        "skipped": audit["skipped"],
        "crm_customers_modified": 0,
        "new_promotions_counted": 0,
    }


def audit_promoted_continuity(conn) -> dict:
    """Classify promoted customers lacking initial outbox/task into safe,
    non-overlapping recovery actions (P0-E)."""
    rep = INV.report(conn, limit=1000, include_items=True)
    ft_missing = [it for it in rep["items"] if it["next_action"] == "first_touch_missing_task"]
    missing_task_recovery = []
    mx_pending_ready = []
    preserved_other = []
    for it in ft_missing:
        cid = it.get("customer_id")
        pid = it.get("candidate_id")
        diag = it.get("first_touch_readiness")
        if not cid or not pid:
            continue
        cust_row = conn.execute(
            "SELECT id, name, country, domain, status, owner_user_id, source_primary, source_ref, excluded, merged_into FROM customers WHERE id=?",
            (cid,),
        ).fetchone()
        if not cust_row:
            continue
        cust = dict(cust_row)
        if cust.get("excluded") or cust.get("merged_into"):
            continue
        if FT.communication(conn, cid) or FT.outboxes(conn, cid):
            continue
        open_tasks = conn.execute(
            "SELECT id, task_type, processing_state FROM tasks WHERE customer_id=? AND status='open'",
            (cid,),
        ).fetchall()
        entry = {
            "candidate_id": pid,
            "customer_id": cid,
            "name": cust.get("name"),
            "country": cust.get("country"),
            "diagnosis": diag,
            "reason": it.get("reason"),
            "source_ref": cust.get("source_ref"),
            "open_tasks": [dict(t) for t in open_tasks],
            "in_v2_canary": bool(V2.cohort_allows(cid)),
        }
        if diag == "missing_contact_research_task" and not open_tasks and not V2.cohort_allows(cid):
            missing_task_recovery.append(entry)
        elif diag == "ordinary_source_bound_route_ready" and not V2.cohort_allows(cid):
            unverified_official = [
                dict(r) for r in conn.execute(
                    """SELECT id, email, source, verify_result, email_mx
                       FROM contacts
                       WHERE customer_id=? AND COALESCE(is_do_not_send,0)=0
                         AND COALESCE(trim(email),'')<>''
                         AND (verify_result IS NULL OR verify_result='待核验' OR email_mx IS NULL)
                         AND (source LIKE 'Prospect Discovery%' OR source LIKE 'Agent官网研究:%')
                       ORDER BY is_primary DESC, id""",
                    (cid,),
                )
            ]
            entry["unverified_official_contacts"] = unverified_official
            mx_pending_ready.append(entry)
        else:
            preserved_other.append(entry)
    return {
        "total_first_touch_missing": len(ft_missing),
        "missing_task_recovery": missing_task_recovery,
        "mx_pending_ready": mx_pending_ready,
        "preserved_other_count": len(preserved_other),
    }


def recover_promoted_continuity(
    conn, *, apply: bool = False, verify_mx: bool = False, check_fn=None,
) -> dict:
    """Idempotently recover genuinely missing post-promotion research tasks (19)
    and optionally MX-verify unverified promoted official contacts for the ready
    route cohort (5). Never creates outbound drafts, never approves/sends."""
    audit = audit_promoted_continuity(conn)
    tasks_created = []
    source_refs_linked = []
    mx_verified = []
    if apply:
        stamp = now_str()
        for item in audit["missing_task_recovery"]:
            cid = item["customer_id"]
            pid = item["candidate_id"]
            # Re-verify no open task, communication, or outbox appeared concurrently
            if FT.communication(conn, cid) or FT.outboxes(conn, cid):
                continue
            if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1", (cid,)).fetchone():
                continue
            # Repair missing customers.source_ref only when prospect_candidates.crm_customer_id matches
            if not item.get("source_ref"):
                p_link = conn.execute(
                    "SELECT id FROM prospect_candidates WHERE id=? AND crm_customer_id=?",
                    (pid, cid),
                ).fetchone()
                if p_link:
                    conn.execute(
                        "UPDATE customers SET source_ref=?, updated_at=? WHERE id=? AND COALESCE(source_ref,'')=''",
                        (pid, stamp, cid),
                    )
                    SV.log_change(
                        conn, "customers", cid, "source_ref", None, pid,
                        reason="P0-E: backfill missing source_ref matching prospect_candidates.crm_customer_id",
                        actor="p0e_continuity_recovery",
                    )
                    source_refs_linked.append({"customer_id": cid, "candidate_id": pid})
            STAGE.seed(conn, cid)
            e = POST.evidence(conn, cid)
            init_state = POST.WAIT if e["ready"] else POST.DUE
            action_text = (
                "V3 晋升后：采购联系人研究及核验"
                if init_state == POST.WAIT
                else "V3 晋升后：企业证据补充"
            )
            tid = C.add_task(
                conn, IdGen(conn, "tasks", "TSK"), cid,
                action=action_text, due_date=stamp[:10],
            )
            if tid:
                conn.execute(
                    """UPDATE tasks
                       SET task_type=?, processing_state=?, kind='action',
                           is_send=0, requires_approval=1,
                           next_worker_at=?, note=?, updated_at=?
                       WHERE id=?""",
                    (
                        POST.TYPE, init_state,
                        stamp if init_state == POST.DUE else None,
                        f"P0-E continuity recovery for {pid}\nV3 post-promotion: {e['reason']}",
                        stamp, tid,
                    ),
                )
                SV.log_change(
                    conn, "tasks", tid, "p0e_continuity_recovery", None, init_state,
                    reason=f"Recovered missing post-promotion research task ({e['reason']})",
                    actor="p0e_continuity_recovery",
                )
                tasks_created.append({"task_id": tid, "customer_id": cid, "candidate_id": pid, "state": init_state})

        if verify_mx:
            checker = check_fn or EC.check
            for item in audit["mx_pending_ready"]:
                cid = item["customer_id"]
                if FT.communication(conn, cid) or FT.outboxes(conn, cid):
                    continue
                for ct in item.get("unverified_official_contacts") or []:
                    email = str(ct.get("email") or "").strip().lower()
                    if not email:
                        continue
                    try:
                        res = checker(email, check_mx=True)
                    except Exception:
                        continue
                    ok = str(res.get("result") or "") == "通过" and str(res.get("mx_status") or "") == "ok"
                    if not ok:
                        continue
                    conn.execute(
                        """UPDATE contacts
                           SET email_mx=1, verify_result='通过', verified_at=?,
                               verify_note=COALESCE(NULLIF(verify_note,''), 'P0-E官网已入库邮箱MX技术通过')
                           WHERE id=? AND customer_id=? AND COALESCE(is_do_not_send,0)=0
                             AND (verify_result IS NULL OR verify_result='待核验' OR email_mx IS NULL)""",
                        (stamp, ct["id"], cid),
                    )
                    SV.log_change(
                        conn, "contacts", ct["id"], "p0e_mx_verify", ct.get("verify_result"), "通过",
                        reason=f"P0-E MX technical check passed for {email}",
                        actor="p0e_continuity_recovery",
                    )
                    mx_verified.append({"customer_id": cid, "contact_id": ct["id"], "email": email})
    return {
        "apply": bool(apply),
        "verify_mx": bool(verify_mx),
        "eligible_missing_tasks": len(audit["missing_task_recovery"]),
        "eligible_mx_ready": len(audit["mx_pending_ready"]),
        "preserved_other_count": audit["preserved_other_count"],
        "tasks_created_count": len(tasks_created),
        "tasks_created": tasks_created,
        "source_refs_linked": source_refs_linked,
        "mx_verified": mx_verified,
        "outbound_created": 0,
        "auto_approved": 0,
    }
