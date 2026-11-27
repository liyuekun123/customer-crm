"""AQ-04C three-company proposal installation, explicit --apply and no CRM side effects."""
from __future__ import annotations
import argparse,json,sqlite3,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import aq04c_commercial_pilot as C
LIVE=(ROOT/"server/data/lanjing_crm.db").resolve()
LUOKE=(ROOT/"server/data/luoke_crm.db").resolve()

def run(database,apply=False):
    path=Path(database).resolve()
    qa=(path.name=="lanjing_qa.db" and path.parent.name.startswith("aq04c_") and
        path.parent.parent==(ROOT/"backups").resolve())
    if path==LUOKE or not (path==LIVE or qa):
        raise ValueError("AQ04C refuses any non-Lanjing database")
    conn=sqlite3.connect(str(path),timeout=15)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        before={t:conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in
                ("customers","contacts","tasks","email_outbox","whatsapp_outbox",
                 "prospect_product_matches","prospect_candidates","quotes","aq04b_feedback_reviews")}
        seed=C.seed(conn)
        after={t:conn.execute("SELECT COUNT(*) FROM "+t).fetchone()[0] for t in before}
        if before!=after:raise ValueError("commercial tables changed in proposal seed")
        if conn.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise ValueError("SQLite integrity failed")
        res={"mode":"applied" if apply else "dry_run","seed":seed,
             "proposals":conn.execute("SELECT COUNT(*) FROM aq04c_review_proposals").fetchone()[0],
             "commercial_unchanged":True,"no_outbox":True}
        if apply:conn.commit()
        else:conn.rollback()
        return res
    except Exception:
        conn.rollback();raise
    finally:conn.close()

if __name__=="__main__":
    a=argparse.ArgumentParser()
    a.add_argument("--database",default=str(LIVE))
    a.add_argument("--apply",action="store_true")
    opt=a.parse_args()
    print(json.dumps(run(opt.database,opt.apply),ensure_ascii=False,indent=2))
