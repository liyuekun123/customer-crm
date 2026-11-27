"""AQ quotation ledger repair: replay one VERIFIED Chemvera sent quotation.

Read-only by default. It never sends email, generates a new outbound event,
edits the original message, or touches Luoke. The sole allowlisted QA DB is
a snapshot of Lanjing production taken before this repair.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import commercial_progress_projector as CPP
import company_runtime_scope as CRS
import luoke_business_context as LBC

LIVE = (ROOT / "server/data/lanjing_crm.db").resolve()
QA = (ROOT / "backups/chemvera_quote_recovery_20261023_213421/lanjing_qa.db").resolve()
CID, MID, EID = "CUS-0003", "EML-0026", "EVT-0024"
EXPECTED = {
    "UV-234": ("UV-234 powder", 13.00),
    "UV-P": ("UV-P powder", 12.30),
    "HALS-944": ("HALS-944 granule", 8.95),
    "HALS-770": ("HALS-770 powder", 4.65),
}
PROTECTED = ("customers", "contacts", "email_outbox", "events", "tasks", "whatsapp_outbox")


def _one(db, sql, args=()):
    row = db.execute(sql, args).fetchone()
    return dict(row) if row else None


def _check_evidence(db):
    customer = _one(db, "SELECT id,name FROM customers WHERE id=?", (CID,))
    email = _one(db, "SELECT * FROM email_outbox WHERE id=?", (MID,))
    event = _one(db, "SELECT * FROM events WHERE id=?", (EID,))
    if not customer or customer["name"].casefold() != "chemvera":
        raise ValueError("Chemvera CRM identity mismatch")
    if not email or not event:
        raise ValueError("source mail/event missing")
    if (
        email["customer_id"] != CID
        or email["crm_event_id"] != EID
        or email["status"] not in ("sent", "sent_archive_failed")
        or not email["sent_at"]
        or not email["smtp_message_id"]
        or email["to_addr"].casefold() != "rajesh.modak@chemvera.com"
        or event["customer_id"] != CID
        or event["direction"] != "out"
        or event["channel"] != "email"
        or event["message_id"] != email["smtp_message_id"]
        or event["body"] != email["body_text"]
    ):
        raise ValueError("not an authenticated, matching, sent Chemvera quote")
    parsed = CPP.parse_explicit_quotes(db, event["body"])
    parsed_map = {x["product_code"]: x for x in parsed}
    if len(parsed) != 4 or set(parsed_map) != set(EXPECTED):
        raise ValueError("parser extracted unexpected product list")
    for code, (form_name, price) in EXPECTED.items():
        quote = parsed_map[code]
        if (
            quote["source_product"].casefold() != form_name.casefold()
            or abs(quote["price"] - price) >= 0.000001
            or quote["currency"] != "USD"
            or quote["unit"] != "kg"
            or quote["incoterm"] != "FOB"
            or quote["destination"] != "Qingdao"
        ):
            raise ValueError("product/price/term evidence mismatch for " + code)
    return parsed


def _assert_persisted(db):
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM quotes WHERE customer_id=? AND event_id=?", (CID, EID)
    )]
    if len(rows) != 4 or {row["product_code"] for row in rows} != set(EXPECTED):
        raise ValueError("persisted quote count/product set mismatch")
    for row in rows:
        code = row["product_code"]
        name, price = EXPECTED[code]
        if (
            row["product_name"].casefold() != name.casefold()
            or abs(row["price"] - price) >= 0.000001
            or row["currency"] != "USD"
            or row["unit"] != "kg"
            or row["incoterm"] != "FOB"
            or row["destination"] != "Qingdao"
            or name.casefold() not in (row["note"] or "").casefold()
        ):
            raise ValueError("incorrect persisted quote for " + code)
    return [{key: row[key] for key in (
        "id", "customer_id", "event_id", "product_code", "product_name",
        "price", "currency", "unit", "incoterm", "destination", "created_at",
    )} for row in rows]


def replay(path, apply=False):
    file = Path(path).resolve()
    if (
        file not in (LIVE, QA)
        or CRS.active_company() != "LANJING"
        or LBC.PUBLIC_BRAND != "lanjing"
    ):
        raise ValueError("only the Lanjing live database or fixed QA snapshot is allowed")
    db = sqlite3.connect(str(file), timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        before = {t: db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in PROTECTED}
        prices = _check_evidence(db)
        prior = [dict(x) for x in db.execute(
            "SELECT * FROM quotes WHERE customer_id=? AND event_id=?", (CID, EID)
        )]
        if prior and len(prior) != 4:
            raise ValueError("partial quote history requires review, not silent overwrite")
        if apply:
            projection = CPP.project_event(db, EID, actor="chemvera_quote_recovery")
            rows = _assert_persisted(db)
            if len(prior) == 0 and projection["quotes_created"] != 4:
                raise ValueError("expected to insert exactly 4 quotes")
            if len(prior) == 4 and projection["quotes_created"] != 0:
                raise ValueError("duplicate quote insertion")
        else:
            projection = {"would_create": 4 if not prior else 0}
            rows = []
        after = {t: db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in PROTECTED}
        if before != after:
            raise ValueError("source and outbound records have unexpectedly changed")
        result = {
            "mode": "applied" if apply else "dry_run",
            "source_email": MID, "source_event": EID, "customer": CID,
            "price_lines_verified": len(prices), "projection": projection,
            "quotes": rows,
            "protected_record_counts_unchanged": True,
            "sent_any_email": False,
        }
        if apply:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("database integrity failure")
            db.commit()
        else:
            db.rollback()
        return result
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default=str(LIVE))
    parser.add_argument("--apply", action="store_true")
    a = parser.parse_args()
    print(json.dumps(replay(a.database, a.apply), ensure_ascii=False, indent=2))
