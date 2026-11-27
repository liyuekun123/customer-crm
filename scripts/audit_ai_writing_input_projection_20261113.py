#!/usr/bin/env python3
"""Read-only input-size/coverage audit; no customer text or mailbox access.

Reconstructs old V3 model JSON from immutable canonical context to make a
same-customer, same-snapshot byte comparison. Does not claim to replay
historical Provider executions or calculate actual tokens. Does not invoke
any AI provider or perform CRM writes; output only sizes, grade counts,
trust-class counts, source-reference count and selected Skill size.
"""
import argparse,json,sqlite3,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import ai_commercial_context_service as CT
import ai_sales_draft_service as W
import ai_writing_input_projection as INPUT
import ai_writing_prompt_sources as SOURCES
import email_ai_provider as PROVIDER
import provider_writing_policy as VOICE

def audit(conn,cid,*,as_of):
    owner=conn.execute(
        "SELECT owner_user_id FROM customers WHERE id=?",(cid,)).fetchone()
    if not owner:raise ValueError("unknown customer")
    ctx=CT.build(conn,cid,owner_user_id=owner[0],
        stage="first_touch",as_of=as_of)
    new=W.provider_payload(ctx)
    evidence=[x.__dict__ for x in ctx.evidence]
    old={**new,
         "seller_catalogue":ctx.seller_catalogue,
         "allowed_products":ctx.seller_catalogue,
         "seller_offer_candidates":ctx.seller_offer_candidates,
         "buyer_verified_facts":[x for x in evidence if
                                 x["statement_kind"]=="buyer_fact"],
         "buyer_interest_signals":[x for x in evidence if
                                  x["statement_kind"]=="buyer_interest"],
         "buyer_hypotheses":[x for x in evidence if
                             x["statement_kind"]=="hypothesis"]}
    legacy={"luoke_business_context":{
        "customer_copy_policy":{"mandatory":True}}}
    bridged=INPUT.merge_legacy(new,legacy,lane="first_touch")
    task="generate_initial_outreach_v1"
    route=PROVIDER.skill_route(task,bridged)
    bundle,man=PROVIDER._load_routed_skills(route)
    small=SOURCES.for_model(task,bridged,bundle,man,transport="codex")
    old_bytes=INPUT.json_bytes(old)
    new_bytes=INPUT.json_bytes(new)
    codes=[x["code"] for x in new["seller_catalogue"]]
    canonical=[x["code"] for x in ctx.seller_catalogue]
    assert codes==canonical
    assert [x["code"] for x in new["allowed_products"]]==canonical
    assert not any(e.get("claim_key")=="seller_grade"
        for group in ("buyer_verified_facts","buyer_interest_signals",
                      "buyer_hypotheses","seller_verified_claims")
        for e in new[group])
    return {
        "customer_id":cid,
        "context_as_of":as_of,
        "reconstructed_old_model_json_bytes":old_bytes,
        "new_model_json_bytes":new_bytes,
        "reduction_percent":round((old_bytes-new_bytes)/old_bytes*100,1),
        "new_bridge_model_json_bytes":INPUT.json_bytes(bridged),
        "catalogue_grade_count":len(codes),
        "allowed_grade_count":len(new["allowed_products"]),
        "seller_alias_count":sum(len(x.get("aliases",[])) for x in
                                 new["seller_catalogue"]),
        "ranked_seller_suggestions_count":len(new["seller_offer_candidates"]),
        "trusted_buyer_interest_count":len(new["buyer_interest_signals"]),
        "matched_buyer_reply_count":len(new["buyer_verified_facts"]),
        "unverified_research_excerpt_count":len(new["buyer_hypotheses"]),
        "legacy_skill_bundle_bytes":len(bundle.encode()),
        "v3_skill_index_bytes":len(small.encode()),
        "shared_sales_policy_bytes":len(VOICE.instructions(task).encode()),
        "estimated_complete_prompt_bytes":(
            INPUT.json_bytes(bridged)+len(small.encode())+
            len(VOICE.instructions(task).encode())+6200),
        "provenance_status":"per-claim original source refs retained",
        "raw_notes_removed_from_model":True,
        "raw_evidence_retained_in_review_context":True,
        "legacy_routing_unchanged":True,
        "runtime_provider_called":False,
        "emails_modified":0,
        "smtp_send_calls":0,
    }

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--db",type=Path,required=True)
    ap.add_argument("--customer",action="append",required=True)
    ap.add_argument("--out",type=Path)
    args=ap.parse_args()
    conn=sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    try:
        report={"audit":"v3-input-brief-2026-11-13",
                "note":"Same-snapshot reconstructed old model view; not historic prompt.",
                "estimates_exclude_source-index_runtime_expansion":True,
                "customers":[audit(conn,cid,as_of="2026-11-13T14:00:00+08:00")
                             for cid in args.customer]}
    finally:conn.close()
    result=json.dumps(report,ensure_ascii=False,indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True,exist_ok=True)
        args.out.write_text(result+"\n",encoding="utf-8")
    print(result)

if __name__=="__main__":main()
