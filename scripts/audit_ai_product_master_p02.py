#!/usr/bin/env python3
"""Read-only reconciliation of official grade-row QA JSON vs live seller master.

No OCR or PDF modification; the approved catalogue production process has
a traceable original-row parity manifest. Never create a product from an
unverified external Agent suggestion. Run with --db and --catalogue-rows.
"""
import argparse,json,sqlite3,sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import ai_product_master_service as M

def _identities(grade):
    text=str(grade).strip().upper()
    if "(" in text and text.endswith(")"):
        base,alias=text.split("(",1)
        return [base.strip(),alias[:-1].strip()]
    return [x.strip() for x in text.split("/") if x.strip()]

def audit(conn,official_rows,*,check_grades=None):
    live=M.load(conn)
    lookup=M.catalogue_index(live)
    items=[]
    matched=set()
    for entry in official_rows:
        label=str(entry.get("grade") or "").strip()
        identities=_identities(label)
        canonicals={lookup.get(M.key(x)) for x in identities}
        canonicals.discard(None)
        if len(canonicals)>1:
            status="ambiguous_alias_collision"
        elif not canonicals or any(x not in lookup for x in identities):
            status="unmapped_catalogue_grade_or_alias"
        else:
            status="mapped"
        canonical=next(iter(canonicals)) if len(canonicals)==1 else None
        if canonical:matched.add(canonical)
        items.append({"catalogue_grade":label,"page":entry.get("catalogue_page"),
            "master_code":canonical,"status":status,
            "identity_tokens":identities})
    master_codes={M.key(x["code"]) for x in live}
    disc_aliases=[{"canonical_code":x["code"],
                   "discovery_profile_code":x["discovery_profile_code"]}
                  for x in live if x["discovery_profile_code"] and
                  M.key(x["discovery_profile_code"])!=M.key(x["code"])]
    extras=[{"code":x["code"],"source":x.get("source"),
             "discovery_enabled":x["discovery_enabled"]}
            for x in live if M.key(x["code"]) not in matched]
    requested={str(code):{
         "catalogue_canonical":lookup.get(M.key(code)),
         "in_official_booklet":lookup.get(M.key(code)) in matched,
         "no_live_stock_certificate_guarantee":True}
         for code in check_grades or []}
    return {"audit_schema":"ai-product-master-reconciliation-v1",
        "seller_product_master_count":len(live),
        "approved_catalogue_row_count":len(official_rows),
        "catalogue_mapped_count":sum(x["status"]=="mapped" for x in items),
        "catalogue_unresolved":[x for x in items if x["status"]!="mapped"],
        "master_additions_outside_this_catalogue":extras,
        "established_discovery_alias_profiles":disc_aliases,
        "grade_queries":requested,
        "all_catalogue_rows_mapped":all(x["status"]=="mapped" for x in items),
        "no_product_or_email_data_writes":True,
        "source_truth":"approved_catalogue_row_manifest_plus_existing_CRM_product_master"}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--db",type=Path,required=True)
    parser.add_argument("--catalogue-rows",type=Path,required=True)
    parser.add_argument("--grade",action="append",default=[])
    parser.add_argument("--out",type=Path)
    args=parser.parse_args()
    rows=json.loads(args.catalogue_rows.read_text())
    conn=sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    try:
        result=audit(conn,rows,check_grades=args.grade)
    finally:
        conn.close()
    report=json.dumps(result,ensure_ascii=False,indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True,exist_ok=True)
        args.out.write_text(report+"\n")
    print(report)
    if not result["all_catalogue_rows_mapped"]:raise SystemExit(2)

if __name__=="__main__":main()
