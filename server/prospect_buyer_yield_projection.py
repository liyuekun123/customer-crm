"""Historical, strictly read-only evidence-to-contact funnel.

Counts distinct eligible prospect companies, not page hits or guesses.
This is a cohort snapshot; it does not claim a causal lift or deliveries.
"""
from __future__ import annotations

from urllib.parse import urlparse
import re

VERSION = "buyer-contact-yield-v1"
_STAFF_URL = re.compile(
    r"(?:^|[/_-])(?:team|staff|employees?|people|leadership|management|"
    r"procurement|purchasing|our.experts|equipe|equipo|ekibimiz|mitarbeiter)"
    r"(?:[/_.-]|$)", re.I
)


def report(conn, readiness_items: list[dict]) -> dict:
    """Return transparent cohort denominators from original saved evidence."""
    eligible={
        x["id"] for x in readiness_items
        if x.get("status") in {"discovered","qualified"}
        and x.get("buyer_fit_evidence") and x.get("country_confirmed")
        and x.get("identity_verified")
    }
    all_pages = 0
    active_pages = set()
    active_staff_pages = set()
    staff_pages = 0
    eligible_site_pages = 0
    eligible_staff_pages = 0
    for row in conn.execute(
        """SELECT candidate_id,source_url FROM prospect_evidence
           WHERE evidence_type='website_page'"""
    ):
        all_pages += 1
        cid = row["candidate_id"]
        url = str(row["source_url"] or "")
        path = urlparse(url).path.lower()
        staff = bool(_STAFF_URL.search(path))
        if staff:
            staff_pages += 1
        if cid in eligible:
            eligible_site_pages += 1
            active_pages.add(cid)
            if staff:
                eligible_staff_pages += 1
                active_staff_pages.add(cid)
    with_names, with_mailbox, accepted_roles = set(), set(), set()
    for row in conn.execute(
        """SELECT candidate_id,name,job_title,email,verification_status,
                  source_type,role_type
           FROM prospect_contacts
           WHERE name IS NOT NULL AND trim(name)<>''
             AND job_title IS NOT NULL AND trim(job_title)<>''"""
    ):
        cid = row["candidate_id"]
        if cid not in eligible:
            continue
        if not str(row["source_type"] or "").startswith("company_"):
            continue
        with_names.add(cid)
        if row["email"]:
            with_mailbox.add(cid)
        if (row["verification_status"] == "accepted"
                and row["role_type"] in {"procurement","supply_chain",
                                         "technical","rd","product"}
                and row["email"]):
            accepted_roles.add(cid)
    pending_proof = sum(
        bool(x.get("buyer_contact_handoff",{}).get("cached_verified_named_contacts"))
        for x in readiness_items if x["id"] in eligible
    )
    accepted_proof = sum(
        bool(x.get("buyer_contact_handoff",{}).get("accepted_named_contacts"))
        for x in readiness_items if x["id"] in eligible
    )
    return {
        "version": VERSION,
        "cohort": "active_discovered_or_qualified_identity_target_buyer_country_confirmed",
        "eligible_companies": len(eligible),
        "eligible_companies_with_saved_website_page": len(active_pages),
        "eligible_companies_with_staff_like_page_url": len(active_staff_pages),
        "eligible_companies_with_official_named_role": len(with_names),
        "eligible_companies_with_official_named_role_and_email": len(with_mailbox),
        "eligible_companies_with_accepted_role_and_email": len(accepted_roles),
        "eligible_companies_with_exact_page_named_proof_pending": pending_proof,
        "eligible_companies_with_exact_page_named_proof_accepted": accepted_proof,
        "historical_saved_website_pages_all_statuses": all_pages,
        "historical_staff_like_page_urls_all_statuses": staff_pages,
        "eligible_website_pages": eligible_site_pages,
        "eligible_staff_like_page_urls": eligible_staff_pages,
        "definition": (
            "Snapshot of saved CRM data, not research-run causal attribution. "
            "Staff page URL is a heuristic and may miss staff cards on contact pages. "
            "Named role/email is not verified personal procurement authority unless "
            "exact original first-party page proof is independently confirmed."
        ),
        "no_outbound_authority": True,
        "read_only": True,
    }
