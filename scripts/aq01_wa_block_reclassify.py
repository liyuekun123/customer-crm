"""AQ-01 bounded, idempotent normalization of stale Lanjing WA-only hold text.

No WA, SMTP, AI, approval, promotion, or external calls. Status and retry
schedule remain unchanged. See docs/AQ01_WA_DECOUPLING_20261022.md.
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
import services as SV
from db import now_str

LIVE = (ROOT / "server/data/lanjing_crm.db").resolve()
LUOKE = (ROOT / "server/data/luoke_crm.db").resolve()
ROLES = {"procurement", "supply_chain", "rd", "technical", "product", "management"}


def host(url):
    value = str(url or "").strip().lower()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    return (urlsplit(value).hostname or "").removeprefix("www.").strip(".")


def official_contact(contact, candidate):
    source = host(contact["source_url"])
    company = host(candidate["domain"] or candidate["website"])
    return bool(
        source and company and
        (source == company or source.endswith("." + company)) and
        (contact["is_gateway"] or contact["role_type"] in ROLES)
    )


def run(db_path, *, apply, expected):
    path = Path(db_path).resolve()
    snapshot_allowed = path.name == "lanjing_before.db" and (ROOT / "backups") in path.parents
    if path == LUOKE or not (path == LIVE or snapshot_allowed):
        raise RuntimeError("AQ-01 only permits Lanjing live database or dedicated Lanjing backup copy")
    con = sqlite3.connect(str(path), timeout=8)
    con.row_factory = sqlite3.Row
    try:
        if apply:
            con.execute("BEGIN IMMEDIATE")
        candidates = [dict(x) for x in con.execute(
            """SELECT * FROM prospect_candidates
               WHERE discovery_status='on_hold'
                 AND contact_research_outcome='wa_lookup_retry'
                 AND hold_reason LIKE 'WhatsApp 注册核验暂不可用%'
                 AND crm_customer_id IS NULL ORDER BY id"""
        )]
        if expected is not None and len(candidates) != expected:
            raise RuntimeError("Live WA cohort changed: expected %s, got %s; no update" % (expected, len(candidates)))
        before_counts = [
            con.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
            for name in ("customers", "tasks", "email_outbox", "whatsapp_outbox")
        ]
        out = []
        for candidate in candidates:
            contacts = [dict(x) for x in con.execute(
                """SELECT * FROM prospect_contacts
                   WHERE candidate_id=? AND verification_status='accepted'
                     AND TRIM(COALESCE(email,''))<>'' AND source_type LIKE 'company_%'""",
                (candidate["id"],),
            )]
            independent = any(official_contact(x, candidate) for x in contacts)
            has_product = bool(con.execute(
                "SELECT 1 FROM prospect_product_matches WHERE candidate_id=? LIMIT 1",
                (candidate["id"],),
            ).fetchone())
            if independent:
                reason = (
                    "AQ-01 已核验独立官网 accepted 邮箱/转介入口；WhatsApp 未开通不影响该邮箱证据。"
                    + ("具体产品匹配和 Promotion Guard 待独立复核（AQ-02）；尚未授权外联。"
                       if not has_product else "后续仍须通过完整 Promotion Guard；尚未授权外联。")
                )
            else:
                reason = (
                    "AQ-01 WhatsApp 独立桥尚未验收；尚无已核验的独立官网邮箱/转介入口，"
                    "保持原暂缓及重试日期；有新安全联系人证据后再评估。"
                )
            out.append({"id": candidate["id"], "independent_email": independent, "product_match": has_product})
            if apply:
                con.execute(
                    """UPDATE prospect_candidates SET hold_reason=?,updated_at=?
                       WHERE id=? AND discovery_status='on_hold'
                         AND contact_research_outcome='wa_lookup_retry'
                         AND hold_reason LIKE 'WhatsApp 注册核验暂不可用%'
                         AND crm_customer_id IS NULL""",
                    (reason, now_str(), candidate["id"]),
                )
                updated = dict(con.execute(
                    "SELECT * FROM prospect_candidates WHERE id=?", (candidate["id"],)
                ).fetchone())
                SV.log_changes(
                    con, "prospect_candidates", candidate["id"], candidate, updated,
                    reason="AQ-01 WA-dependent hold message normalization; business state retained",
                    actor="aq01_wa_decoupling",
                )
        after_counts = [
            con.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
            for name in ("customers", "tasks", "email_outbox", "whatsapp_outbox")
        ]
        if before_counts != after_counts:
            raise RuntimeError("Safety invariant failed; rollback")
        if apply:
            con.commit()
        return {"db": str(path), "mode": "apply" if apply else "dry_run",
                "cohort": len(out), "independent_email": sum(x["independent_email"] for x in out),
                "missing_independent_email": sum(not x["independent_email"] for x in out),
                "unchanged_business_counts": before_counts == after_counts, "items": out}
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--database", required=True)
    a.add_argument("--apply", action="store_true")
    a.add_argument("--expected", type=int)
    opts = a.parse_args()
    print(json.dumps(run(opts.database, apply=opts.apply, expected=opts.expected), ensure_ascii=False))
