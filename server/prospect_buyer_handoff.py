"""Strict read-only named-buyer proof and commercial handoff projection.

Verification of an actual person is distinct from authorizing a promotion
or sending mail. This module never fetches, inserts contacts, promotes or
generates correspondence.
"""
from __future__ import annotations

import prospect_contact_role_intelligence as ROLE
import prospect_identity_risk as IDENTITY

VERSION = "buyer-contact-commercial-handoff-v1"


def _active_buyer(candidate: dict) -> bool:
    return bool(
        candidate.get("discovery_status") in {"discovered", "qualified"}
        and not candidate.get("crm_customer_id")
        and candidate.get("country_validation_status") == "confirmed"
        and candidate.get("buyer_fit") in {"target_buyer", "distributor_buyer"}
        and not IDENTITY.needs_repair(candidate.get("company_name"), candidate.get("domain"))
    )


def evidence(conn, candidate: dict, contact: dict) -> dict | None:
    """Validate one accepted/verified *named* person on original official HTML.

    Never treat a departmental mailbox or LinkedIn-only name as a direct
    recipient. Full business gates and original page proof are mandatory.
    """
    if not _active_buyer(candidate):
        return None
    if contact.get("verification_status") not in {"accepted", "verified"}:
        return None
    if contact.get("is_gateway") or not contact.get("email"):
        return None
    if ROLE.departmental_function(contact.get("email")):
        return None
    return ROLE.named_buyer_page_proof(conn, candidate, contact)


def projection(conn, candidate: dict, *, preloaded_contacts: list[dict] | None = None) -> dict:
    """One read model suitable for QG-03 and Agent Work handoff diagnostics."""
    if not _active_buyer(candidate):
        return {
            "version": VERSION, "candidate_id": candidate["id"],
            "handoff": "blocked_candidate_gate", "accepted_named_contacts": 0,
            "cached_verified_named_contacts": 0, "evidence_ids": [],
            "promotion_authorized": False, "draft_authorized": False,
            "send_authorized": False,
        }
    accepted, cached, refs = 0, 0, []
    if preloaded_contacts is not None:
        contact_rows = [
            c for c in preloaded_contacts
            if c.get("verification_status") in ("accepted", "verified")
            and c.get("name") is not None and c.get("email") is not None
        ]
        contact_rows.sort(
            key=lambda c: (
                -(int(c.get("is_primary") or 0)),
                -(float(c.get("confidence") or 0)),
                str(c.get("id") or ""),
            )
        )
        contact_rows = contact_rows[:80]
    else:
        contact_rows = [
            dict(row)
            for row in conn.execute(
                """SELECT * FROM prospect_contacts
                   WHERE candidate_id=? AND verification_status IN ('accepted','verified')
                     AND name IS NOT NULL AND email IS NOT NULL
                   ORDER BY is_primary DESC, confidence DESC, id LIMIT 80""",
                (candidate["id"],),
            )
        ]
    for contact in contact_rows:
        proof = evidence(conn, candidate, contact)
        if not proof:
            continue
        refs.append(proof["evidence_id"])
        if contact["verification_status"] == "accepted":
            accepted += 1
        else:
            cached += 1
    return {
        "version": VERSION, "candidate_id": candidate["id"],
        "handoff": (
            "existing_commercial_guard" if accepted else
            "cached_named_buyer_verification" if cached else
            "no_verified_named_buyer"
        ),
        "accepted_named_contacts": accepted,
        "cached_verified_named_contacts": cached,
        "evidence_ids": sorted(set(refs)),
        "promotion_authorized": False, "draft_authorized": False,
        "send_authorized": False,
        "human_approval_required": True,
        "unverified_purchase_claims": True,
    }
