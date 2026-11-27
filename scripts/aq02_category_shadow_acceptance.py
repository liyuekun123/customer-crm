"""AQ-02A/B ten-case quality audit: dry-run default; writes shadow rows only."""
from __future__ import annotations
import argparse
import json
import sqlite3
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import prospect_category_fit_service as CF
from db import now_str

FROZEN=ROOT/"backups/aq01_wa_decoupling_20261022_212319/aq02_b_grade_baseline.json"
REVIEW=ROOT/"docs/AQ02_B_COHORT_REVIEW_20261023.json"
LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
LEGACY=(ROOT/"server/data/luoke_crm.db").resolve()


def inspect_counts(conn):
    return {t:conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
            for t in ("prospect_candidates","prospect_evidence","prospect_product_matches",
                      "customers","contacts","tasks","email_outbox","whatsapp_outbox")}


def run(database, *, apply=False):
    dbfile=Path(database).resolve()
    if dbfile==LEGACY or not (dbfile==LIVE or dbfile.parent.name.startswith("aq02_ab_")):
        raise ValueError("only independent Lanjing operational DB or AQ-02 test copy is authorized")
    review=json.loads(REVIEW.read_text(encoding="utf-8"))
    frozen=json.loads(FROZEN.read_text(encoding="utf-8"))
    if review.get("advisory_only") is not True or review.get("company_scope")!="LANJING":
        raise ValueError("review must explicitly remain Lanjing advisory only")
    con=sqlite3.connect(str(dbfile),timeout=9)
    con.row_factory=sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        before=inspect_counts(con)
        results=CF.persist_cohort(con,frozen["candidates"],review["cohort"],now_str())
        after=inspect_counts(con)
        if after!=before:
            raise RuntimeError("AQ-02 modified a commercial or prospect data table!")
        count=con.execute("SELECT COUNT(*) FROM prospect_category_fit_shadow WHERE candidate_id IN ("+
            ",".join("?" for _ in results)+")",tuple(x["candidate_id"] for x in results)).fetchone()[0]
        assert count==10
        result={"mode":"applied" if apply else "dry_run","cohort":count,
                "decisions":{verdict:sum(x["verdict"]==verdict for x in results)
                             for verdict in sorted(CF.VERDICTS)},
                "categories":{x["candidate_id"]:x["categories"] for x in results},
                "sku_or_purchase_proof_granted":False,
                "commercial_tables_unchanged":before==after,
                "outbound_created":False}
        if apply:
            con.commit()
        else:
            con.rollback()
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--database",default=str(LIVE))
    a.add_argument("--apply",action="store_true")
    opts=a.parse_args()
    print(json.dumps(run(opts.database,apply=opts.apply),ensure_ascii=False,indent=2))
