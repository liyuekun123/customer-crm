"""Idempotent, evidence-labelled owner-approved CRM contact-lead import.

No SMTP, no draft, no send permission, no inferred employment/purchasing role.
Run from customer-crm with: .venv/bin/python scripts/import_contact_leads_20261123.py
"""
from __future__ import annotations
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from db import get_conn, IdGen
from importers.common import add_contact
import services as SV

# Named public business leads. Current role and purchasing authority are
# deliberately UNVERIFIED, including historical reports/trade directories.
LEADS = [
    (
        "CUS-0234", "Serap Aydoğan", "serap.aydogan@mutlumasterbatch.com.tr",
        "2021 REACH test report liaison; current role unverified", "其他",
        "https://www.mutlumasterbatch.com.tr/belge/ReachTURT210139150.pdf",
        "Public 2021 company test report supplies this name and email. Historical only; not evidence of current employment or a purchasing function.",
    ),
    (
        "CUS-0234", "Sümeyra Nur Coşkun", "sumeyra.coskun@mutlumasterbatch.com.tr",
        "Historical company business/publicity contact; current affiliation unverified", "其他",
        "https://tr.linkedin.com/posts/s%C3%BCmeyra-nur-co%C5%9Fkun-758531341_mutlumasterbatch-plastiksanayi-masterbatchsolutions-activity-7345340215311368193-psJh",
        "2025 corporate promotional post. Later LinkedIn profile references another company; do not treat as current staff or procurement.",
    ),
    (
        "CUS-0234", "Aykut Ayan", "export@mutlumasterbatch.com.tr",
        "Export Sales Manager (2025 exhibitor catalogue; now unverified)", "其他",
        "https://plast-expo.ma/wp-content/uploads/2025/06/CATALOGUE-PLASTEXPO-PACKEXPO-2025.pdf",
        "2025 exhibitor directory names Aykut Ayan and general export@ address. NOT a personal inbox, purchasing contact, or verified current title.",
    ),
    (
        "CUS-0235", "Joseph Loh", None,
        "Managing Director (MPMA directory, current status not independently confirmed)", "老板",
        "https://www.mpmadirectory.org.my/members/bold-vision-sdn-bhd",
        "Malaysian Plastics Manufacturers Association names chief executive. No personal business email published; do not infer one.",
    ),
    (
        "CUS-0235", "Jimmy Chuah", None,
        "Sales & Marketing Manager (MPMA directory; current unverified)", "其他",
        "https://www.mpmadirectory.org.my/members/bold-vision-sdn-bhd",
        "Named business-enquiry contact in association listing, NOT procurement. No published personal email; no guessed address.",
    ),
    (
        "CUS-0255", "Rachit (surname unverified)", "rachit@suryamb.com",
        "Named recruiting/corporate coordination email; procurement position unverified", "其他",
        "https://www.linkedin.com/company/surya-compounds-masterbatches/",
        "Company hiring announcements CC or request applications to rachit@suryamb.com. Not procurement evidence; not eligible for automatic purchasing outreach.",
    ),
]


def run():
    conn = get_conn(str(Path(__file__).resolve().parents[1] /
                        "server" / "data" / "lanjing_crm.db"))
    created = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        generator = IdGen(conn, "contacts", "CON")
        for customer, name, email, role, role_class, source_url, evidence in LEADS:
            actual = conn.execute(
                "SELECT id FROM customers WHERE id=?", (customer,)
            ).fetchone()
            if not actual:
                raise ValueError(f"Customer missing: {customer}")
            if email:
                existing = conn.execute(
                    """SELECT id FROM contacts WHERE customer_id=?
                       AND lower(trim(ifnull(email,'')))=? LIMIT 1""",
                    (customer, email.lower()),
                ).fetchone()
            else:
                existing = conn.execute(
                    """SELECT id FROM contacts WHERE customer_id=?
                       AND name=? AND email IS NULL LIMIT 1""",
                    (customer, name),
                ).fetchone()
            if existing:
                continue
            contact_id = add_contact(
                conn, generator, customer, name=name, email=email, role=role,
                role_class=role_class, source="Public research:" + source_url,
                notes=evidence + " | Source: " + source_url +
                      " | Recorded 2026-11-23. Buyer role and address current status unverified.",
                is_primary=0, is_fallback=0, is_do_not_send=0,
            )
            if not contact_id:
                raise RuntimeError(f"Contact creation failed: {customer}/{name}")
            SV.log_change(
                conn, "contacts", contact_id, "name", None, name,
                reason="用户授权加入公开具名线索；保留原始来源，岗位/在职未核验，不授予自动发信资格",
                actor="usr_alex",
            )
            created.append((customer, contact_id, name))
        # Explicitly label these public historical/business leads as pending
        # independent checking. A discovered address is NOT SMTP/MX proof or
        # evidence that a named person currently works in procurement.
        marked = 0
        for customer,name,email,role,role_class,source_url,evidence in LEADS:
            source="Public research:" + source_url
            rows=conn.execute(
                """SELECT id FROM contacts WHERE customer_id=? AND name=?
                   AND source=? AND verify_result IS NULL""",
                (customer,name,source),
            ).fetchall()
            for item in rows:
                conn.execute(
                    """UPDATE contacts SET verify_result='待核验',
                       verify_note='公开来源联系人线索；当前任职/采购职责/邮箱有效性未独立核实'
                       WHERE id=? AND verify_result IS NULL""",
                    (item["id"],),
                )
                SV.log_change(
                    conn,"contacts",item["id"],"verify_result",None,"待核验",
                    reason="公开线索不得自动当作现任采购或可发信人员",
                    actor="usr_alex",
                )
                marked += 1
        conn.commit()
        for row in created:
            print("|".join(row))
        print("created", len(created))
        print("verification_pending_marked",marked)
        return created
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    run()
