"""Install AQ-04B append-only human feedback ledger. No prospect/commercial mutation.

Dry-run by default. --apply only active Lanjing DB or private AQ-04B QA clone.
"""
from __future__ import annotations
import argparse,json,sqlite3,sys
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import aq04b_feedback_calibration as FB

LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
LUOKE=(ROOT/"server/data/luoke_crm.db").resolve()


def apply(database, *, write=False):
    path=Path(database).resolve()
    qa=(path.name=="lanjing_qa.db" and path.parent.name.startswith("aq04b_")
        and path.parent.parent==(ROOT/"backups").resolve())
    if path==LUOKE or not (path==LIVE or qa):
        raise ValueError("AQ-04B cannot modify Luoke or an unapproved DB")
    conn=sqlite3.connect(str(path))
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        before={t:conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0]
                for t in ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                          "prospect_candidates","prospect_product_matches","quotes")}
        FB.ensure_schema(conn)
        after={t:conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in before}
        if after!=before:raise ValueError("commercial count drift")
        assert conn.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        count=conn.execute("SELECT COUNT(*) FROM aq04b_feedback_reviews").fetchone()[0]
        result={"mode":"applied" if write else "dry_run",
                "ledger_rows":count,"commercial_unchanged":before==after,
                "no_email_or_wa_action":True}
        if write:conn.commit()
        else:conn.rollback()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:conn.close()


if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--database",default=str(LIVE))
    a.add_argument("--apply",action="store_true")
    opts=a.parse_args()
    print(json.dumps(apply(opts.database,write=opts.apply),ensure_ascii=False,indent=2))
