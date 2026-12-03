"""Read-only WhatsApp registration lookup for prospect contacts.

This service never sends WhatsApp messages and never creates/approves outbox
items. It only queues WA Bridge number checks and reconciles their results.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from db import IdGen, get_conn, now_str
from importers import common as C
import services as SV
import prospect_contact_service as PCS
import prospect_score_service as PSS
import whatsapp_scheduler_client as WSC

TERMINAL = {"registered", "not_registered", "invalid", "unavailable", "error"}


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _international_phone(value) -> str | None:
    phone = PCS.normalize_phone(value)
    if not phone or not phone.startswith("+"):
        return None
    digits = _digits(phone)
    if not 7 <= len(digits) <= 15:
        return None
    return "+" + digits


def _host(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").lower().strip(".")
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


def _same_official_domain(source_url: str | None, domain: str | None, website: str | None) -> bool:
    source = _host(source_url)
    company = _host(domain) or _host(website)
    if not source or not company:
        return False
    return source == company or source.endswith("." + company) or company.endswith("." + source)


def _temporary_research_dnd(contact: dict) -> bool:
    return bool(
        str(contact.get("source") or "").startswith("Agent官网研究:")
        or "自动核验通过前禁止外发" in str(contact.get("verify_note") or "")
        or "【Agent官网联系人候选】" in str(contact.get("notes") or "")
    )


def _result_source(result: dict) -> str:
    detail = result.get("result") if isinstance(result.get("result"), dict) else {}
    return str(detail.get("source") or "wa_bridge")[:120]


def _sync_promoted_contact(conn, row: dict, whatsapp: str, queried_digits: str) -> list[str]:
    """Fill WA on the exact CRM contact created from this prospect contact.

    Promotion preserves a deterministic provenance marker in contacts.notes, so
    this does not rely on fuzzy name/company matching.
    """
    candidate = conn.execute(
        "SELECT crm_customer_id FROM prospect_candidates WHERE id=?",
        (row.get("candidate_id"),),
    ).fetchone()
    customer_id = candidate["crm_customer_id"] if candidate else None
    if not customer_id:
        return []
    marker = f"Prospect {row.get('candidate_id')} / contact {row.get('id')}"
    changed = []
    for formal in conn.execute(
        """SELECT id,phone,whatsapp FROM contacts
           WHERE customer_id=? AND notes LIKE ?""",
        (customer_id, marker + "%"),
    ).fetchall():
        if _digits(formal["phone"]) != queried_digits:
            continue
        if str(formal["whatsapp"] or "").strip():
            continue
        conn.execute("UPDATE contacts SET whatsapp=? WHERE id=?", (whatsapp, formal["id"]))
        changed.append(formal["id"])
    return changed


def _apply_result(conn, row: dict, result: dict) -> dict:
    """Apply one Bridge result only if it still belongs to the current phone."""
    status = str(result.get("status") or "pending").strip().lower()
    job_id = str(result.get("id") or row.get("wa_lookup_job_id") or "").strip() or None
    queried_digits = _digits(result.get("phoneE164"))
    current_digits = _digits(row.get("phone"))

    if queried_digits and current_digits and queried_digits != current_digits:
        conn.execute(
            """UPDATE prospect_contacts
               SET wa_lookup_status='not_checked',wa_checked_at=NULL,
                   wa_lookup_source=NULL,wa_lookup_job_id=NULL,updated_at=?
               WHERE id=?""",
            (now_str(), row["id"]),
        )
        return {
            "ok": True, "contact_id": row["id"], "status": "stale_ignored",
            "reason": "contact phone changed after lookup was queued",
        }

    if status == "pending" or result.get("state") == "pending":
        conn.execute(
            """UPDATE prospect_contacts
               SET wa_lookup_status='pending',wa_lookup_job_id=?,
                   wa_lookup_source='wa_bridge',updated_at=?
               WHERE id=?""",
            (job_id, now_str(), row["id"]),
        )
        return {"ok": True, "contact_id": row["id"], "status": "pending", "job_id": job_id}

    if status not in TERMINAL:
        status = "error"

    checked_at = now_str()
    source = _result_source(result)
    whatsapp = None
    if status == "registered" and result.get("registered") is True and queried_digits:
        whatsapp = "+" + queried_digits

    promoted_contact_ids = []
    if whatsapp:
        conn.execute(
            """UPDATE prospect_contacts
               SET whatsapp=CASE WHEN whatsapp IS NULL OR TRIM(whatsapp)='' THEN ? ELSE whatsapp END,
                   wa_lookup_status=?,wa_checked_at=?,wa_lookup_source=?,wa_lookup_job_id=?,updated_at=?
               WHERE id=?""",
            (whatsapp, status, checked_at, source, job_id, checked_at, row["id"]),
        )
        promoted_contact_ids = _sync_promoted_contact(conn, row, whatsapp, queried_digits)
        prospect_activation = activate_registered_prospect_gateway(conn, row["id"])
        activation = activate_registered_official_gateway(conn, row["id"])
        woken_gate_task_ids = (
            _wake_recovery_gates_for_registered_whatsapp(conn, activation["customer_id"])
            if activation.get("activated") and activation.get("customer_id") else []
        )
    else:
        conn.execute(
            """UPDATE prospect_contacts
               SET wa_lookup_status=?,wa_checked_at=?,wa_lookup_source=?,
                   wa_lookup_job_id=?,updated_at=?
               WHERE id=?""",
            (status, checked_at, source, job_id, checked_at, row["id"]),
        )
    return {
        "ok": True, "contact_id": row["id"], "status": status,
        "registered": result.get("registered"), "job_id": job_id,
        "source": source, "whatsapp": whatsapp,
        "promoted_contact_ids": promoted_contact_ids,
        "prospect_gateway_activation": prospect_activation if whatsapp else None,
        "gateway_activation": activation if whatsapp else None,
        "woken_gate_task_ids": woken_gate_task_ids if whatsapp else [],
        "result": result.get("result"),
    }


def auto_eligible(contact: dict) -> bool:
    if contact.get("verification_status") == "rejected":
        return False
    if contact.get("whatsapp"):
        return False
    if str(contact.get("wa_lookup_status") or "not_checked") != "not_checked":
        return False
    if not str(contact.get("source_type") or "").startswith("company_"):
        return False
    return _international_phone(contact.get("phone")) is not None


def candidate_lookup_candidates(conn, candidate_id: str) -> list[dict]:
    """Official same-domain prospect phones safe for existence-only WA lookup.

    This is intentionally pre-promotion safe: it only verifies whether an
    official-site number is registered on WhatsApp. It never creates an outbox
    row and never sends a message.
    """
    rows = [dict(r) for r in conn.execute(
        """SELECT pc.*,p.domain company_domain,p.website company_website
           FROM prospect_contacts pc
           JOIN prospect_candidates p ON p.id=pc.candidate_id
           WHERE pc.candidate_id=? AND pc.verification_status<>'rejected'
           ORDER BY pc.confidence DESC,pc.id""",
        (candidate_id,),
    ).fetchall()]
    out = []
    for row in rows:
        if not auto_eligible(row):
            continue
        if not _same_official_domain(
            row.get("source_url"), row.get("company_domain"), row.get("company_website")
        ):
            continue
        phone = _international_phone(row.get("phone"))
        if not phone:
            continue
        out.append({
            "candidate_id": row["candidate_id"],
            "prospect_contact_id": row["id"],
            "phone_e164": phone,
            "source_type": row.get("source_type"),
            "source_url": row.get("source_url"),
            "role_type": row.get("role_type"),
            "is_gateway": bool(row.get("is_gateway")),
            "confidence": float(row.get("confidence") or 0),
            "wa_lookup_status": row.get("wa_lookup_status") or "not_checked",
        })
    return out


def recovery_lookup_candidates(conn, customer_id: str) -> list[dict]:
    """Official-site phone candidates safe for existence-only WA lookup.

    Unlike bounce send-recovery selection, this does not require the contact to
    already be accepted or send-enabled. The lookup itself sends no message.
    """
    rows = [dict(r) for r in conn.execute(
        """SELECT pc.*,p.domain company_domain,p.website company_website
           FROM prospect_contacts pc
           JOIN prospect_candidates p ON p.id=pc.candidate_id
           WHERE p.crm_customer_id=?
             AND pc.verification_status<>'rejected'
           ORDER BY pc.confidence DESC,pc.id""",
        (customer_id,),
    ).fetchall()]
    out = []
    for row in rows:
        # Gate Recovery may retry transiently indeterminate Bridge results.
        # Confirmed negatives remain terminal and are never re-queried here.
        if row.get("verification_status") == "rejected" or row.get("whatsapp"):
            continue
        lookup_status = str(row.get("wa_lookup_status") or "not_checked")
        if lookup_status not in {"not_checked", "pending", "unavailable", "error"}:
            continue
        if not str(row.get("source_type") or "").startswith("company_"):
            continue
        if not _same_official_domain(
            row.get("source_url"), row.get("company_domain"), row.get("company_website")
        ):
            continue
        phone = _international_phone(row.get("phone"))
        if not phone:
            continue
        matching_formal_ids = [
            str(c["id"]) for c in conn.execute(
                "SELECT id,phone FROM contacts WHERE customer_id=?",
                (customer_id,),
            ).fetchall()
            if _digits(c["phone"]) == _digits(phone)
        ]
        out.append({
            "candidate_id": row["candidate_id"],
            "prospect_contact_id": row["id"],
            "formal_contact_ids": matching_formal_ids,
            "phone_e164": phone,
            "source_type": row.get("source_type"),
            "source_url": row.get("source_url"),
            "role_type": row.get("role_type"),
            "verification_status": row.get("verification_status"),
            "wa_lookup_status": row.get("wa_lookup_status") or "not_checked",
        })
    return out


def activate_registered_prospect_gateway(conn, prospect_contact_id: str) -> dict:
    """Activate a registered official-site number before CRM promotion.

    Registration proves only that the official company number has a WhatsApp
    account. It is therefore classified strictly as a referral gateway, never
    procurement. This function creates no outbox row and sends nothing.
    """
    row = conn.execute(
        """SELECT pc.*,p.crm_customer_id,p.domain company_domain,p.website company_website,
                  p.discovery_status,p.contact_research_outcome
           FROM prospect_contacts pc
           JOIN prospect_candidates p ON p.id=pc.candidate_id
           WHERE pc.id=?""",
        (prospect_contact_id,),
    ).fetchone()
    if not row:
        return {"activated": False, "reason": "prospect_contact_not_found"}
    pc = dict(row)
    if str(pc.get("crm_customer_id") or "").strip():
        return {"activated": False, "reason": "already_promoted_to_crm"}
    registered = _international_phone(pc.get("whatsapp"))
    phone = _international_phone(pc.get("phone"))
    if (
        str(pc.get("wa_lookup_status") or "") != "registered"
        or not registered or not phone
        or _digits(registered) != _digits(phone)
        or not str(pc.get("source_type") or "").startswith("company_")
        or not _same_official_domain(
            pc.get("source_url"), pc.get("company_domain"), pc.get("company_website")
        )
    ):
        return {"activated": False, "reason": "registered_official_identity_not_proven"}

    now = now_str()
    before_contact = dict(pc)
    conn.execute(
        """UPDATE prospect_contacts
           SET verification_status='accepted',
               role_type=CASE WHEN role_type IN ('','unknown') THEN 'general' ELSE role_type END,
               is_gateway=1,
               gateway_reason='official company phone + WhatsApp registration',
               verification_reason='official-site phone confirmed registered on WhatsApp; referral gateway only',
               updated_at=?
           WHERE id=?""",
        (now, prospect_contact_id),
    )
    after_contact = conn.execute(
        "SELECT * FROM prospect_contacts WHERE id=?", (prospect_contact_id,)
    ).fetchone()
    if after_contact:
        SV.log_changes(
            conn, "prospect_contacts", prospect_contact_id,
            before_contact, dict(after_contact),
            reason="官网公开号码经 WA Bridge 确认注册；仅激活 Prospect 转介入口",
            actor="wa_lookup",
        )

    score = PSS.recalculate(conn, pc["candidate_id"])
    candidate_before = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (pc["candidate_id"],)
    ).fetchone()
    candidate_before = dict(candidate_before) if candidate_before else {}
    buyer_fit = str(candidate_before.get("buyer_fit") or "")
    safely_gateway_ready = bool(
        buyer_fit in {"target_buyer", "distributor_buyer"}
        and float(score.get("total_score") or 0) >= 40
        and float(score.get("product_score") or 0) > 0
        and float(score.get("industry_score") or 0) > 0
        and str(candidate_before.get("country_validation_status") or "") != "mismatch"
    )
    target_status = "qualified" if safely_gateway_ready else "discovered"
    if str(candidate_before.get("contact_research_outcome") or "") in {
        "wa_lookup_pending", "wa_lookup_retry",
    } or str(candidate_before.get("discovery_status") or "") == "on_hold":
        conn.execute(
            """UPDATE prospect_candidates
               SET discovery_status=?,next_contact_review_at=NULL,hold_reason=NULL,
                   contact_research_status='researched',
                   contact_research_outcome='wa_registered_gateway',
                   last_contact_research_at=?,updated_at=?
               WHERE id=? AND crm_customer_id IS NULL""",
            (target_status, now, now, pc["candidate_id"]),
        )
    candidate_after = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (pc["candidate_id"],)
    ).fetchone()
    if candidate_after and candidate_before:
        SV.log_changes(
            conn, "prospect_candidates", pc["candidate_id"],
            candidate_before, dict(candidate_after),
            reason="WA 注册核验完成，立即唤醒 Prospect 自动开发队列",
            actor="wa_lookup",
        )
    return {
        "activated": True,
        "candidate_id": pc["candidate_id"],
        "prospect_contact_id": prospect_contact_id,
        "whatsapp": registered,
        "gateway_only": True,
        "discovery_status": target_status,
        "score": score,
    }


def activate_registered_official_gateway(conn, prospect_contact_id: str) -> dict:
    """Promote confirmed registration to a company referral gateway, never procurement.

    Only an exact, same-domain official-site phone may be activated. A manual DND
    is preserved; only the temporary research DND is released.
    """
    row = conn.execute(
        """SELECT pc.*,p.crm_customer_id,p.domain company_domain,p.website company_website
           FROM prospect_contacts pc
           JOIN prospect_candidates p ON p.id=pc.candidate_id
           WHERE pc.id=?""",
        (prospect_contact_id,),
    ).fetchone()
    if not row:
        return {"activated": False, "reason": "prospect_contact_not_found"}
    pc = dict(row)
    customer_id = str(pc.get("crm_customer_id") or "").strip()
    registered = _international_phone(pc.get("whatsapp"))
    phone = _international_phone(pc.get("phone"))
    if (
        not customer_id
        or str(pc.get("wa_lookup_status") or "") != "registered"
        or not registered or not phone
        or _digits(registered) != _digits(phone)
        or not str(pc.get("source_type") or "").startswith("company_")
        or not _same_official_domain(
            pc.get("source_url"), pc.get("company_domain"), pc.get("company_website")
        )
    ):
        return {"activated": False, "reason": "registered_official_identity_not_proven"}

    now = now_str()
    conn.execute(
        """UPDATE prospect_contacts
           SET verification_status='accepted',
               role_type=CASE WHEN role_type IN ('','unknown') THEN 'general' ELSE role_type END,
               is_gateway=1,
               gateway_reason='official company phone + WhatsApp registration',
               verification_reason='official-site phone confirmed registered on WhatsApp',
               updated_at=?
           WHERE id=?""",
        (now, prospect_contact_id),
    )

    formal_rows = [dict(r) for r in conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? ORDER BY id", (customer_id,)
    ).fetchall() if _digits(r["phone"]) == _digits(phone)]
    activated_ids = []
    preserved_dnd_ids = []
    marker = f"Prospect {pc['candidate_id']} / contact {prospect_contact_id}"
    for formal in formal_rows:
        if bool(formal.get("is_do_not_send")) and not _temporary_research_dnd(formal):
            preserved_dnd_ids.append(formal["id"])
            continue
        old_wa = formal.get("whatsapp")
        conn.execute(
            """UPDATE contacts
               SET whatsapp=?,is_do_not_send=0,
                   role_class=CASE WHEN TRIM(COALESCE(role_class,''))='' THEN 'sales_referral' ELSE role_class END,
                   verified_at=?,verify_result='通过',
                   verify_note='官网公开号码 + WhatsApp注册确认；仅作为公司转介入口'
               WHERE id=?""",
            (registered, now, formal["id"]),
        )
        if old_wa != registered:
            SV.log_change(
                conn, "contacts", formal["id"], "whatsapp", old_wa, registered,
                reason="官网公开号码经 WA Bridge 确认注册；仅激活公司转介入口", actor="wa_lookup",
            )
        activated_ids.append(formal["id"])

    if not formal_rows:
        cid = C.add_contact(
            conn, IdGen(conn, "contacts", "CON"), customer_id,
            name=None, role="Official WhatsApp gateway", role_class="sales_referral",
            phone=phone, whatsapp=registered, is_primary=0, is_fallback=1,
            is_do_not_send=0, source="Gate Recovery / official WhatsApp registration",
            notes=marker + (f" / {pc.get('source_url')}" if pc.get("source_url") else ""),
        )
        if cid:
            conn.execute(
                """UPDATE contacts SET verified_at=?,verify_result='通过',
                   verify_note='官网公开号码 + WhatsApp注册确认；仅作为公司转介入口'
                   WHERE id=?""",
                (now, cid),
            )
            activated_ids.append(cid)

    return {
        "activated": bool(activated_ids),
        "customer_id": customer_id,
        "candidate_id": pc["candidate_id"],
        "prospect_contact_id": prospect_contact_id,
        "whatsapp": registered,
        "contact_ids": activated_ids,
        "preserved_manual_dnd_ids": preserved_dnd_ids,
        "gateway_only": True,
    }


def _wake_recovery_gates_for_registered_whatsapp(conn, customer_id: str) -> list[str]:
    now = now_str()
    task_ids = []
    rows = conn.execute(
        """SELECT g.id,g.task_id FROM task_gates g
           JOIN tasks t ON t.id=g.task_id
           WHERE g.customer_id=? AND g.status='open' AND t.status='open'
             AND g.gate_type IN ('no_valid_email','no_confirmed_whatsapp','no_contact')""",
        (customer_id,),
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE task_gates SET next_check_at=?,updated_at=?,last_result=?
               WHERE id=? AND status='open'""",
            (now, now, "new_registered_whatsapp_evidence", row["id"]),
        )
        conn.execute(
            """UPDATE tasks SET processing_state='idle',due_date=?,next_worker_at=?,updated_at=?
               WHERE id=? AND status='open'""",
            (now, now, now, row["task_id"]),
        )
        task_ids.append(row["task_id"])
    return task_ids


def bounce_lookup_candidates(conn, customer_id: str) -> list[dict]:
    """Return safe step-5 official website-phone candidates; no lookup here."""
    rows = [
        dict(r) for r in conn.execute(
            """SELECT pc.*
               FROM prospect_contacts pc
               JOIN prospect_candidates p ON p.id=pc.candidate_id
               WHERE p.crm_customer_id=?
                 AND pc.verification_status='accepted'
               ORDER BY pc.is_fallback DESC,pc.is_primary DESC,
                        CASE pc.role_type
                          WHEN 'procurement' THEN 0
                          WHEN 'supply_chain' THEN 1
                          WHEN 'rd' THEN 2
                          WHEN 'technical' THEN 3
                          WHEN 'management' THEN 4
                          WHEN 'sales_referral' THEN 5
                          WHEN 'general' THEN 6 ELSE 7 END,
                        pc.confidence DESC,pc.id""",
            (customer_id,),
        ).fetchall()
    ]
    out = []
    for row in rows:
        if not auto_eligible(row):
            continue
        marker = f"Prospect {row.get('candidate_id')} / contact {row.get('id')}"
        formal = conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=? AND notes LIKE ?
               ORDER BY is_primary DESC,is_fallback DESC,id LIMIT 1""",
            (customer_id, marker + "%"),
        ).fetchone()
        if not formal:
            continue
        formal = dict(formal)
        if bool(formal.get("is_do_not_send")):
            continue
        phone = _international_phone(row.get("phone"))
        if not phone or _digits(formal.get("phone")) != _digits(phone):
            continue
        if str(formal.get("whatsapp") or "").strip():
            continue
        out.append({
            "candidate_id": row["candidate_id"],
            "prospect_contact_id": row["id"],
            "formal_contact_id": formal["id"],
            "phone_e164": phone,
            "source_type": row.get("source_type"),
            "source_url": row.get("source_url"),
            "role_type": row.get("role_type"),
            "wa_lookup_status": row.get("wa_lookup_status") or "not_checked",
        })
    return out


def queue_contact(conn, candidate_id: str, contact_id: str, *, force: bool = False) -> dict:
    row = conn.execute(
        "SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?",
        (contact_id, candidate_id),
    ).fetchone()
    if not row:
        raise KeyError(contact_id)
    contact = dict(row)
    phone = _international_phone(contact.get("phone"))
    if not phone:
        raise ValueError("手机号缺少明确国家代码，暂不能查询 WhatsApp")
    if contact.get("verification_status") == "rejected":
        raise ValueError("已拒绝联系人不执行 WhatsApp 查询")
    if contact.get("whatsapp") and not force:
        return {
            "ok": True, "contact_id": contact_id, "status": "already_whatsapp",
            "whatsapp": contact.get("whatsapp"),
        }
    if (
        contact.get("wa_lookup_status") == "pending"
        and contact.get("wa_lookup_job_id")
        and not force
    ):
        return {
            "ok": True, "contact_id": contact_id, "status": "pending",
            "job_id": contact.get("wa_lookup_job_id"),
        }

    try:
        result = WSC.create_phone_lookup(phone)
    except WSC.WhatsAppSchedulerError:
        conn.execute(
            """UPDATE prospect_contacts
               SET wa_lookup_status='error',wa_checked_at=?,wa_lookup_source='wa_bridge',
                   wa_lookup_job_id=NULL,updated_at=? WHERE id=?""",
            (now_str(), now_str(), contact_id),
        )
        raise

    applied = _apply_result(conn, contact, result)
    return applied


def queue_researched_contacts(conn, candidate_id: str, contacts: list[dict]) -> dict:
    queued = 0
    skipped = 0
    errors = []
    for contact in contacts:
        fresh = conn.execute(
            "SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?",
            (contact.get("id"), candidate_id),
        ).fetchone()
        if not fresh or not auto_eligible(dict(fresh)):
            skipped += 1
            continue
        try:
            result = queue_contact(conn, candidate_id, fresh["id"])
            if result.get("status") == "pending":
                queued += 1
            else:
                skipped += 1
        except Exception as exc:
            errors.append({"contact_id": fresh["id"], "error": str(exc)})
    conn.commit()
    return {"queued": queued, "skipped": skipped, "errors": errors}


def sync_pending(limit: int = 30) -> dict:
    conn = get_conn()
    try:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT * FROM prospect_contacts
                   WHERE wa_lookup_status='pending' AND wa_lookup_job_id IS NOT NULL
                   ORDER BY updated_at,id LIMIT ?""",
                (max(1, min(int(limit), 100)),),
            )
        ]
        items = []
        for row in rows:
            try:
                result = WSC.phone_lookup(row["wa_lookup_job_id"])
                items.append(_apply_result(conn, row, result))
            except WSC.WhatsAppSchedulerError as exc:
                # Bridge transport failure does not prove lookup failure. Keep
                # pending so the next background cycle can reconcile it.
                items.append({
                    "ok": False, "contact_id": row["id"], "status": "pending",
                    "error": str(exc),
                })
        conn.commit()
        return {
            "ok": not any(not x.get("ok") for x in items),
            "checked": len(rows),
            "completed": sum(1 for x in items if x.get("status") in TERMINAL),
            "pending": sum(1 for x in items if x.get("status") == "pending"),
            "items": items,
        }
    finally:
        conn.close()
