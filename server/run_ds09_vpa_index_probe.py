"""Read-only probe of indexed VPA member result shapes."""
from __future__ import annotations
import json
import prospect_web_search as WS

QUERIES=(
    'site:vpas.vn/en/members/ "Hồ sơ doanh nghiệp"',
    'site:vpas.vn/en/members/ "CÔNG TY"',
    'site:vpas.vn "Q.M.T" plastic VPA',
    'site:vpas.vn/en/members/ plastic company Vietnam',
)

def main():
    for query in QUERIES:
        try:
            rows=list(WS.search(query,limit=10) or [])
        except Exception as exc:
            print(json.dumps({"query":query,"error":f"{type(exc).__name__}: {exc}"},ensure_ascii=False))
            continue
        print(json.dumps({"query":query,"count":len(rows),"rows":[
            {"title":x.get("title"),"url":x.get("url"),"description":x.get("description")}
            for x in rows[:10]
        ]},ensure_ascii=False))

if __name__=="__main__":
    main()
