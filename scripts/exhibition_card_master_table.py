#!/usr/bin/env python3
"""Export one Excel-readable local audit table, without CRM writes.

Each row represents one visual source company-contact combination, a company
without a readable contact, or an image-only reference. Every OCR result and
image remains available from the local SQLite ledger and source paths.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections import Counter
from pathlib import Path

import exhibition_card_ledger as ledger


COLUMNS = [
    "记录类型","来源图片","图片原始完整路径","图片数字顺序",
    "图片SHA256","图片文件时间_创建_UTC","图片文件时间_修改_UTC",
    "图片入台账时间_UTC","图片识字状态","图片视觉类型",
    "图片原始OCR详情路径","图片完整视觉解析路径",
    "企业来源记录ID","图中位置","企业名称_图片原文","企业所在国家",
    "企业官网","企业地址","企业原始备注","感兴趣的产品_图片原文",
    "视觉识别置信度","视觉疑点","未归属笔记","联系人来源记录ID",
    "联系人姓名","职务","邮箱","固定电话","手机","WhatsApp","微信",
    "联系人原始备注","联系人视觉置信度",
    "原CRM匹配结果","原CRM客户编号","原CRM客户完整快照JSON",
    "原CRM联系人编号","原CRM联系人完整快照JSON",
    "客户同步状态","客户同步时间_UTC","客户同步返回编号",
    "客户接口请求原文JSON","客户接口响应原文JSON","客户未同步或失败原因",
    "联系人同步状态","联系人同步时间_UTC","联系人同步返回编号",
    "联系人接口请求原文JSON","联系人接口响应原文JSON",
    "联系人未同步或失败原因",
]


def main():
    db=sqlite3.connect(ledger.DB)
    db.row_factory=sqlite3.Row
    report=ledger.REPORT
    images={r["image_name"]:dict(r) for r in db.execute(
        "SELECT * FROM images ORDER BY sequence")}
    vision={r["image_name"]:dict(r) for r in db.execute(
        "SELECT * FROM vision_images")}
    rows=[]
    seen_images=set()
    for er in db.execute("SELECT * FROM vision_entities ORDER BY image_name,record_index").fetchall():
        e=dict(er)
        img=e["image_name"]
        seen_images.add(img)
        picture=images[img]
        description=vision.get(img,{})
        notes=json.loads(description.get("unassigned_notes_json") or "[]")
        record={
            "记录类型":"历史展会图片中的企业/联系人",
            "来源图片":img,
            "图片原始完整路径":picture["source_path"],
            "图片数字顺序":picture["sequence"],
            "图片SHA256":picture["source_sha256"],
            "图片文件时间_创建_UTC":picture["source_created_at"],
            "图片文件时间_修改_UTC":picture["source_modified_at"],
            "图片入台账时间_UTC":picture["inventoried_at"],
            "图片识字状态":picture["ocr_status"],
            "图片视觉类型":description.get("image_type",""),
            "图片原始OCR详情路径":str((report/"ocr_raw.jsonl").resolve()),
            "图片完整视觉解析路径":str((report/"vision_json"/(Path(img).stem+".json")).resolve()),
            "企业来源记录ID":e["entity_key"],
            "图中位置":e["location_on_image"],
            "企业名称_图片原文":e["company_name"],
            "企业所在国家":e["country"],
            "企业官网":e["website"],
            "企业地址":e["address"],
            "企业原始备注":e["company_notes"],
            "感兴趣的产品_图片原文":e["interest_products"],
            "视觉识别置信度":e["confidence"],
            "视觉疑点":e["interpretation_issues_json"],
            "未归属笔记":json.dumps(notes,ensure_ascii=False),
            "原CRM匹配结果":e["crm_match_method"],
            "原CRM客户编号":e["crm_existing_customer_id"],
            "原CRM客户完整快照JSON":e["crm_original_before_json"],
            "客户同步状态":e["sync_status"],
            "客户同步时间_UTC":e["sync_time"],
            "客户同步返回编号":e["crm_returned_customer_id"],
            "客户接口请求原文JSON":e["crm_request_raw_json"],
            "客户接口响应原文JSON":e["crm_response_raw_json"],
            "客户未同步或失败原因":e["failure_or_block_reason"],
        }
        contacts=[dict(c) for c in db.execute(
            "SELECT * FROM vision_contacts WHERE entity_key=? ORDER BY contact_key",
            (e["entity_key"],))]
        if not contacts:
            rows.append(record)
        for c in contacts:
            item=record.copy()
            item.update({
                "联系人来源记录ID":c["contact_key"],
                "联系人姓名":c["person_name"],
                "职务":c["role"],
                "邮箱":c["email"],
                "固定电话":c["phone"],
                "手机":c["mobile"],
                "WhatsApp":c["whatsapp"],
                "微信":c["wechat"],
                "联系人原始备注":c["notes"],
                "联系人视觉置信度":c["source_confidence"],
                "原CRM联系人编号":c["existing_contact_id"],
                "原CRM联系人完整快照JSON":c["crm_original_contact_before_json"],
                "联系人同步状态":c["sync_status"],
                "联系人同步时间_UTC":c["sync_time"],
                "联系人同步返回编号":c["crm_returned_contact_id"],
                "联系人接口请求原文JSON":c["crm_request_raw_json"],
                "联系人接口响应原文JSON":c["crm_response_raw_json"],
                "联系人未同步或失败原因":c["failure_or_block_reason"],
            })
            rows.append(item)
    for img,picture in images.items():
        if img in seen_images:
            continue
        description=vision.get(img,{})
        rows.append({
           "记录类型":"图片仅有参考资料/未能识别独立企业",
           "来源图片":img,
           "图片原始完整路径":picture["source_path"],
           "图片数字顺序":picture["sequence"],
           "图片SHA256":picture["source_sha256"],
           "图片文件时间_创建_UTC":picture["source_created_at"],
           "图片文件时间_修改_UTC":picture["source_modified_at"],
           "图片入台账时间_UTC":picture["inventoried_at"],
           "图片识字状态":picture["ocr_status"],
           "图片视觉类型":description.get("image_type",""),
           "图片原始OCR详情路径":str((report/"ocr_raw.jsonl").resolve()),
           "图片完整视觉解析路径":str((report/"vision_json"/(Path(img).stem+".json")).resolve()),
           "未归属笔记":description.get("unassigned_notes_json","[]"),
           "视觉疑点":description.get("errors_json","[]"),
           "客户同步状态":"not_submitted",
           "客户未同步或失败原因":"仅有参考资料或未能确认独立企业；不得据此编造 CRM 公司",
        })
    out=report/"11_完整核对总表_逐企业联系人.csv"
    with out.open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=COLUMNS,extrasaction="ignore")
        w.writeheader()
        for item in rows:
            w.writerow({col: item.get(col,"") or "" for col in COLUMNS})
    # Refresh earlier CSV exports against *current* read-only staging values,
    # including every real HTTP POST/PUT receipt. This does not re-run OCR or
    # change any production or private-ledger customer sync status.
    ledger.export(db)
    daily_present=bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_company_import'"
    ).fetchone())
    if daily_present:
        with (report/"12_每日企业同步状态.csv").open(
            "w",encoding="utf-8-sig",newline=""
        ) as f:
            sql=("SELECT batch_key,company_name,first_day_beijing,"
                 "counted_day_beijing,last_day_beijing,started_at,updated_at,"
                 "status,counted_for_day,customer_id,owner_user_id,"
                 "contact_ids_json,result_reason,company_request_json,"
                 "company_response_json,original_crm_full_json "
                 "FROM daily_company_import ORDER BY first_day_beijing,started_at")
            cur=db.execute(sql)
            headers=[col[0] for col in cur.description]
            w=csv.writer(f)
            w.writerow(headers)
            w.writerows(cur)
        with (report/"13_每日实际运行记录.csv").open(
            "w",encoding="utf-8-sig",newline=""
        ) as f:
            cur=db.execute(
                "SELECT run_id,day_beijing,began_at,finished_at,requested_cap,"
                "companies_counted_before,companies_counted_after,"
                "outcomes_json,error FROM daily_import_runs ORDER BY began_at")
            w=csv.writer(f)
            w.writerow([c[0] for c in cur.description])
            w.writerows(cur)
    tally=Counter(r["记录类型"] for r in rows)
    for private_file in report.iterdir():
        if private_file.is_file():
            private_file.chmod(0o600)
    print(json.dumps({"master_rows":len(rows),"image_count":len(images),
                      "row_types":dict(tally),"path":str(out.resolve())},
                     ensure_ascii=False))
    db.close()


if __name__=="__main__":
    main()
