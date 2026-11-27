#!/usr/bin/env python3
"""Consolidated, source-linked DRY-RUN CRM import proposal.

Never writes production CRM. Duplicate grouping is provisional; names,
contacts, and handwritten interests remain unverified historic leads.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

import exhibition_card_ledger as L


def parsed(x,default):
    try:return json.loads(x) if x else default
    except Exception:return default


def simple(x):
    return re.sub(r"[^\w\u4e00-\u9fff]","",(x or "").casefold())


LEGAL_SUFFIXES = (
    "privatelimited", "publiccompanylimited", "pte", "pvtltd", "coinc",
    "companylimited", "limited", "ltd", "inc", "corporation",
    "corp", "gmbh", "company", "co", "sarl", "srl", "sas", "llc"
)


def canonical_company(x):
    x = simple(x)
    for suffix in sorted(LEGAL_SUFFIXES,key=len,reverse=True):
        if x.endswith(suffix) and len(x)>len(suffix)+6:
            x=x[:-len(suffix)]
    return x


def find_possible_existing(company,domains,customers):
    """Provide independent warning, never merge ambiguous companies."""
    normalized=canonical_company(company)
    results=[]
    for c in customers:
        other=canonical_company(c["name"])
        otherdomain=L.domain(c["domain"])
        reason=None
        if otherdomain and otherdomain in domains:
            reason="same_website_domain"
        elif len(normalized)>=9 and normalized==other:
            reason="same_canonical_name"
        elif len(normalized)>=12 and len(other)>=12:
            ratio=SequenceMatcher(None,normalized,other).ratio()
            if ratio>=.91:
                reason="high_name_similarity"
        if reason:
            results.append({"id":c["id"],"name":c["name"],
                            "domain":c["domain"],"reason":reason})
    return results[:12]


def main():
    db=sqlite3.connect(L.DB)
    db.row_factory=sqlite3.Row
    originals=sqlite3.connect("file:"+str(L.PRODUCTION)+"?mode=ro",uri=True)
    originals.row_factory=sqlite3.Row
    existing_customers=[dict(x) for x in originals.execute(
        "SELECT id,name,domain,country,aliases,owner_user_id FROM customers "
        "WHERE merged_into IS NULL")]
    has_daily=bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_company_import'"
    ).fetchone())
    daily={r["batch_key"]:dict(r) for r in db.execute(
        "SELECT * FROM daily_company_import")} if has_daily else {}
    clusters=defaultdict(list)
    without_name=[]
    for row in db.execute("SELECT * FROM vision_entities ORDER BY image_name,record_index"):
        r=dict(row)
        company=str(r.get("company_name") or "").strip()
        if not company:
            without_name.append(r);continue
        key=simple(company)
        # A legal-name exact group is safest. Domain matches must be checked
        # independently, not used to collapse subsidiaries under one owner.
        if len(key) < 4:
            without_name.append(r);continue
        clusters[key].append(r)
    results=[]
    for key,rows in clusters.items():
        names=[str(x["company_name"]) for x in rows]
        name=max(names,key=lambda s:(len(s),s))
        imgs=sorted({x["image_name"] for x in rows})
        domains=sorted({L.domain(x["website"]) for x in rows if L.domain(x["website"])})
        cms={x["crm_existing_customer_id"] for x in rows if x["crm_existing_customer_id"]}
        flags=[]
        if len(domains)>1:flags.append("same name has conflicting website domains")
        if len(cms)>1:flags.append("same name matches multiple existing CRM customers")
        model_issues=[x for r in rows for x in parsed(r["interpretation_issues_json"],[])]
        if any(x["confidence"]=="low" for x in rows):
            flags.append("some source recognitions low confidence")
        contacts=[]
        ids=set()
        for r in rows:
            for x in db.execute("SELECT * FROM vision_contacts WHERE entity_key=? ORDER BY contact_key",(r["entity_key"],)):
                c=dict(x)
                tag=(c["email"].lower() if c["email"] else
                     simple(c["person_name"])+"|"+simple(c["phone"] or c["mobile"]))
                tag=tag or c["contact_key"]
                if tag in ids:
                    continue
                ids.add(tag)
                contacts.append({
                   "source_contact_key":c["contact_key"],
                   "source_image":c["image_name"],
                   "name":c["person_name"] or "",
                   "role":c["role"] or "",
                   "email":c["email"] or "",
                   "phone":c["phone"] or "",
                   "mobile":c["mobile"] or "",
                   "whatsapp":c["whatsapp"] or "",
                   "wechat":c["wechat"] or "",
                   "original_notes":c["notes"] or "",
                   "existing_contact_id":c["existing_contact_id"],
                   "confidence":c["source_confidence"],
                   "sync_status":"not_submitted"
                })
        note_sources=[{
             "image":r["image_name"],"source_sha256":r["source_photo_sha256"],
             "company_notes":r["company_notes"] or "",
             "interest_products":r["interest_products"] or "",
             "location_on_image":r["location_on_image"],
             "record_original_issues":parsed(r["interpretation_issues_json"],[])
             } for r in rows]
        customer_id=next(iter(cms)) if len(cms)==1 else None
        possible_existing=find_possible_existing(name,domains,existing_customers)
        if possible_existing and not customer_id:
            flags.append("possible existing CRM duplicate; manual adjudication needed")
        bundle_id="exhibition-"+hashlib.sha256(key.encode()).hexdigest()[:20]
        profile=(
            "# 历史展会档案转录（内部线索，非澜晶历史业务证明）\n"
            "以下名片/企业兴趣备注来自以前的展会文件，未经独立核验；"
            "不代表客户已与澜晶接触或确认采购。原始 HEIC 保留在来源目录。\n\n"
        )
        for n in note_sources:
            profile+=(
                f"## {n['image']} · SHA256 {n['source_sha256']}\n"
                f"位置：{n['location_on_image']}\n"
                f"名片旁备注：{n['company_notes']}\n"
                f"历史感兴趣产品：{n['interest_products']}\n"
                f"识别疑点：{'; '.join(n['record_original_issues'])}\n\n"
            )
        plan={
          "batch_key":bundle_id,
          "company_name":name,"alias_names":sorted(set(names)),
          "country":next((r["country"] for r in rows if r["country"]), ""),
          "website":next((r["website"] for r in rows if r["website"]), ""),
          "website_domains":domains,
          "source_images":imgs,
          "source_entity_keys":[r["entity_key"] for r in rows],
          "source_records":len(rows),
          "original_company_notes_by_image":note_sources,
          "contact_candidates":contacts,
          "existing_crm_customer_id":customer_id,
          "possible_existing_crm_candidates":possible_existing,
          "crm_original_before_json":next((r["crm_original_before_json"] for r in rows
                                           if r["crm_original_before_json"]),None),
          "crm_create_payload_proposal":{
             "name":name,
             "domain":domains[0] if len(domains)==1 else None,
             "country":next((r["country"] for r in rows if r["country"]), "") or None,
             "notes":("历史展会文件转录；待核验。来源："+", ".join(imgs))[:2500],
             "profile_md":profile,
             "source_primary":"历史展会名片/原始备注（待核验）",
             "on_conflict":"return",
             "reason":"按图片归档及幂等客户接入：保留既有原始 CRM 资料"
          },
          "import_status":"not_submitted",
          "crm_raw_response":None,"crm_returned_customer_id":None,
          "crm_returned_contact_ids":[],
          "review_flags":flags+list(dict.fromkeys(model_issues))[:25],
          "block_reason":"未提交；历史展会未核实资料，正式入库需先核对公司归属、重复企业及联系人"
        }
        prior=daily.get(bundle_id)
        if prior:
            status=str(prior.get("status") or "")
            if status=="not_attempted_plan_fixed":
                plan["block_reason"]="最初计划缺少来源键已修复，尚未向CRM提交"
            else:
                plan["import_status"]=status
                plan["crm_returned_customer_id"]=prior.get("customer_id")
                plan["crm_returned_contact_ids"]=parsed(prior.get("contact_ids_json"),[])
                plan["crm_raw_response"]=parsed(prior.get("company_response_json"),None)
                plan["block_reason"]=prior.get("result_reason") or ""
                plan["last_sync_time_beijing"]=prior.get("updated_at")
        results.append(plan)
    results.sort(key=lambda x:(min(int(re.search(r"\d+",n).group()) for n in x["source_images"]),x["company_name"]))
    file=L.REPORT/"07_去重汇总_待导入计划.jsonl"
    with file.open("w",encoding="utf-8") as f:
        for item in results:f.write(json.dumps(item,ensure_ascii=False)+"\n")
    with (L.REPORT/"08_去重企业及联系人统计.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(("企业批次键","公司名称","出现图片数","图片编号","姓名联系人数量",
                    "现有CRM客户编号（只读匹配）","疑似已有CRM客户","官网","国家",
                    "待审核问题数","同步状态","实际CRM客户编号","实际联系人编号",
                    "最后同步时间_北京时间","原因"))
        for r in results:
            w.writerow((r["batch_key"],r["company_name"],len(r["source_images"]),
                        ",".join(r["source_images"]),len(r["contact_candidates"]),
                        r["existing_crm_customer_id"],
                        "; ".join(x["id"]+":"+x["reason"] for x in r["possible_existing_crm_candidates"]),
                        r["website"],r["country"],
                        len(r["review_flags"]),r["import_status"],
                        r["crm_returned_customer_id"],
                        ", ".join(r["crm_returned_contact_ids"]),
                        r.get("last_sync_time_beijing"),
                        r["block_reason"]))
    with (L.REPORT/"09_公司不明名片待核对.csv").open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(("原始记录键","图片","图中位置","联系电话可见线索","备注",
                    "模型问题","同步状态"))
        for r in without_name:
            w.writerow((r["entity_key"],r["image_name"],r["location_on_image"],
                        "",r["company_notes"],r["interpretation_issues_json"],
                        "not_submitted"))
    potential_pairs=[]
    for i,left in enumerate(results):
        a=canonical_company(left["company_name"])
        if len(a)<6:
            continue
        for right in results[i+1:]:
            b=canonical_company(right["company_name"])
            if len(b)<6:
                continue
            shared=sorted(set(left["website_domains"])&set(right["website_domains"]))
            ratio=SequenceMatcher(None,a,b).ratio()
            substring=min(len(a),len(b))/max(len(a),len(b))
            reason=("same_domain" if shared else
                    "very_close_name" if ratio>=.88 else
                    "subname" if (a in b or b in a) and substring>=.40 else "")
            if reason:
                potential_pairs.append((
                    left["batch_key"],left["company_name"],
                    ",".join(left["source_images"]),
                    right["batch_key"],right["company_name"],
                    ",".join(right["source_images"]),
                    reason,round(ratio,3),"needs_manual_dedup_review"
                ))
    with (L.REPORT/"10_跨图片疑似重复企业.csv").open(
        "w",encoding="utf-8-sig",newline=""
    ) as f:
        w=csv.writer(f)
        w.writerow(("企业1键","企业1名称","企业1图片","企业2键","企业2名称",
                    "企业2图片","疑似重复原因","名称相似度","处理状态"))
        w.writerows(potential_pairs)
    print(json.dumps({
         "vision_record_total":len(results)+len(without_name),
         "vision_named_source_records":sum(len(v) for v in clusters.values()),
         "provisional_unique_companies":len(results),
         "without_company_name":len(without_name),
         "contact_candidates":sum(len(r["contact_candidates"]) for r in results),
         "existing_crm_company_matches":sum(bool(r["existing_crm_customer_id"]) for r in results),
         "possible_cross_photo_duplicates":len(potential_pairs),
         "crm_writes":db.execute(
             "SELECT COUNT(*) FROM sync_attempts WHERE outcome='success'"
         ).fetchone()[0]
    },ensure_ascii=False))
    db.close();originals.close()


if __name__=="__main__":main()
