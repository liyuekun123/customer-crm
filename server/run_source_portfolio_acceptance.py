from __future__ import annotations

import json
from pathlib import Path

from db import get_conn
import prospect_source_portfolio_acceptance as PORTFOLIO

REPORT = Path(__file__).parent / "data" / "source_portfolio_acceptance_20261007.json"


def main():
    conn=get_conn()
    try:
        out=PORTFOLIO.calculate(conn)
        REPORT.write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps(out,ensure_ascii=False,indent=2))
    finally:
        conn.close()


if __name__=="__main__":
    main()
