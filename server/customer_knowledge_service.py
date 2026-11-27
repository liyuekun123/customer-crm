"""KD-01 read-only shared knowledge API for Luoke history / Lanjing preparation.

No old operational database access. No write paths. Historical status is never
interpreted as Lanjing commercial progress or marketing consent.
"""
from __future__ import annotations

from contextlib import closing
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from customer_knowledge_projection import TARGET_FILE

MAX_QUERY_RESULTS = 25


class KnowledgeQueryError(RuntimeError):
    pass


def _connect(path: Path | None = None) -> sqlite3.Connection:
    source = Path(path or TARGET_FILE).expanduser().resolve()
    if not source.is_file():
        raise KnowledgeQueryError("共享客户知识库尚未建立；请先执行 KD-01 投影")
    connection = sqlite3.connect(source.as_uri() + "?mode=ro",uri=True,timeout=8)
    connection.execute("PRAGMA query_only=ON")
    connection.row_factory=sqlite3.Row
    return connection


def _normalize(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+","",str(text or "").strip().lower())


def _domain(text: Any) -> str:
    val=str(text or "").strip().lower()
    val=re.sub(r"^https?://","",val)
    return val.removeprefix("www.").split("/",1)[0].split(":",1)[0].strip(".")


def search_companies(query: str, *, database: Path | None = None,
                     limit: int = 12) -> dict[str, Any]:
    raw=str(query or "").strip()[:260]
    if not raw:
        raise KnowledgeQueryError("请输入企业名称、域名或历史 ID")
    limit=max(1,min(int(limit),MAX_QUERY_RESULTS))
    norm=_normalize(raw)
    domain=_domain(raw)
    matches=[]
    with closing(_connect(database)) as connection:
        for row in connection.execute(
            "SELECT identity_id,legacy_customer_id,name,normalized_name,domain,"
            "country,customer_type,legacy_status,legacy_last_touch_at,legacy_excluded "
            "FROM customer_identity"
        ):
            row=dict(row)
            if raw.upper() in {str(row["legacy_customer_id"]).upper(),
                               str(row["identity_id"]).upper()}:
                rank=0
            elif domain and row.get("domain")==domain:
                rank=1
            elif norm and row["normalized_name"]==norm:
                rank=2
            elif norm and len(norm)>=4 and norm in row["normalized_name"]:
                rank=3
            else:continue
            matches.append((rank,row))
    matches.sort(key=lambda x:(x[0],x[1]["name"]))
    verified = len(matches)==1 and matches[0][0]<=2
    return {
        "query":raw,"company_scope":"SHARED_KNOWLEDGE",
        "historical_company":"LUOKE",
        "lanjing_default_relation":"not_contacted",
        "matches":[{
            **{k:v for k,v in x.items() if k not in ("legacy_status","legacy_last_touch_at")},
            "historical_status_only":x["legacy_status"],
            "historical_last_touch_only":x["legacy_last_touch_at"],
        } for _,x in matches[:limit]],
        "total_matches":len(matches),
        "identity_verified_candidate":verified,
        "identity_resolution":"match_requires_verification" if not verified else "unique_name_or_domain",
    }


def _emails(row: dict) -> list[str]:
    value=str(row.get("business_email") or "")
    return sorted({e.lower() for e in re.findall(
        r"[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}",value
    )})


def history(identity: str, *, contact_email: str = "",
            database: Path | None = None, max_evidence: int = 60) -> dict[str,Any]:
    lookup=str(identity or "").strip()
    if not re.fullmatch(r"(?:KID:CUS-|CUS-)[0-9]+",lookup):
        raise KnowledgeQueryError("需要准确的共享客户 ID 或洛可历史 CUS ID")
    legacy_id=lookup.split(":")[-1]
    lim=max(1,min(int(max_evidence),120))
    with closing(_connect(database)) as connection:
        found=connection.execute(
            "SELECT * FROM customer_identity WHERE legacy_customer_id=?",
            (legacy_id,)
        ).fetchone()
        if found is None:
            raise KnowledgeQueryError("未找到此客户身份")
        cust=dict(found)
        cid=cust["identity_id"]
        contacts=[dict(x) for x in connection.execute(
            "SELECT * FROM contact_identity WHERE customer_identity_id=?"
            " ORDER BY legacy_contact_id",(cid,)
        )]
        restrictions=[dict(x) for x in connection.execute(
            "SELECT * FROM contact_restrictions WHERE customer_identity_id=?"
            " ORDER BY CASE severity WHEN 'hard_block' THEN 0 ELSE 1 END,restriction_id",
            (cid,)
        )]
        evidence=[dict(x) for x in connection.execute(
            "SELECT evidence_id,legacy_record_type,legacy_record_id,evidence_kind,"
            "observed_at,channel,direction,summary,product_codes_json,confidence "
            "FROM knowledge_evidence WHERE customer_identity_id=?"
            " ORDER BY observed_at DESC,evidence_id DESC LIMIT ?",(cid,lim)
        )]
    wanted=contact_email.strip().casefold()
    hard_company=[r for r in restrictions if r["severity"]=="hard_block"
                  and r["channel"]=="all"]
    hard_address=[r for r in restrictions if r["severity"]=="hard_block"
                  and r["channel"]=="email" and wanted and
                  wanted in _emails({"business_email":r.get("address")})]
    manual=[r for r in restrictions if r["severity"]=="manual_review_hold"]
    if hard_company or hard_address:
        eligibility="blocked"
    elif manual:
        eligibility="needs_review"
    else:
        eligibility="verify_new_company_contact_rights"
    for e in evidence:
        try:e["product_codes"]=json.loads(e.pop("product_codes_json"))
        except (TypeError,ValueError):e["product_codes"]=[]
    product_list=sorted({code for item in evidence for code in item["product_codes"]})
    for c in contacts:
        c["email_addresses"]=_emails(c)
    return {
        "identity_id":cid,
        "historical_company":"LUOKE",
        "lanjing_business_relation":"not_contacted",
        "lanjing_sent_count":0,"lanjing_quote_count":0,"lanjing_sample_count":0,
        "company":{
            "name":cust["name"],"domain":cust["domain"],
            "country":cust["country"],"customer_type":cust["customer_type"],
            "legacy_customer_id":legacy_id,
        },
        "historical_only":{
            "status":cust["legacy_status"],
            "last_contact_at":cust["legacy_last_touch_at"],
            "excluded":bool(cust["legacy_excluded"]),
            "exclusion_reason":cust["legacy_exclude_reason"],
        },
        "contacts":contacts,
        "restrictions":restrictions,
        "contact_eligibility":eligibility,
        "explicit_blocking_evidence_refs":[x["evidence_ref"] for x in hard_company+hard_address],
        "manual_review_evidence_refs":[x["evidence_ref"] for x in manual],
        "historical_product_mentions":product_list,
        "evidence":evidence,
        "knowledge_limitations":[
            "These are historical Luoke facts and messages, not permissions or Lanjing outbound records.",
            "Lanjing first email/WhatsApp/LinkedIn must introduce its own supplier identity.",
            "Product codes are historically mentioned, not necessarily verified Lanjing catalog products.",
            "Historical prices, quotations, lead-time and samples require independent Lanjing verification.",
            "Honor all explicit restrictions and review legacy manual holds before marketing.",
        ],
    }


def status(*, database: Path | None = None) -> dict[str,Any]:
    with closing(_connect(database)) as connection:
        metadata={row["key"]:row["value"] for row in
                  connection.execute("SELECT key,value FROM metadata")}
        counts={key:connection.execute(f"SELECT count(*) FROM {key}").fetchone()[0]
                for key in ("customer_identity","contact_identity",
                            "knowledge_evidence","contact_restrictions")}
        severity={x[0]:x[1] for x in connection.execute(
            "SELECT severity,count(*) FROM contact_restrictions GROUP BY severity"
        )}
    return {"ok":True,"company_scope":"SHARED_KNOWLEDGE",
            "historical_company":"LUOKE","active_company":"LANJING",
            "default_relation":"not_contacted",
            "counts":counts,"restriction_severity_counts":severity,
            "source_sha256":metadata.get("source_snapshot_sha256"),
            "built_at":metadata.get("built_at"),
            "source_immutable_archive":True}


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser()
    sel=parser.add_mutually_exclusive_group(required=True)
    sel.add_argument("--search")
    sel.add_argument("--show")
    sel.add_argument("--status",action="store_true")
    parser.add_argument("--email",default="")
    options=parser.parse_args()
    if options.search:result=search_companies(options.search)
    elif options.show:result=history(options.show,contact_email=options.email)
    else:result=status()
    print(json.dumps(result,ensure_ascii=False,indent=2))
