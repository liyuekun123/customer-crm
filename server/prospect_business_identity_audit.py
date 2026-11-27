"""Read-only audit of machine suppliers misclassified as additive buyers.

Scans all active CRM customers, prospect candidates and review-stage emails.
Never runs prospect searches, changes customer rows or approves/sends mail.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
from pathlib import Path

import prospect_business_identity as ROLE

VERSION = "prospect-business-identity-audit-v1"
_GRADE = re.compile(r"\b(?:AO[- ]?\d{3,4}|UV[- ]?\d{2,4}|HALS[- ]?\d{2,4}|"
                    r"antioxidants?|flame retardants?|polymer additives?)\b", re.I)
_MACHINE_TYPE = {"masterbatch", "compounder", "manufacturer", "target_buyer"}


def _row_dicts(conn, statement, arguments=()):
    return [dict(row) for row in conn.execute(statement, arguments).fetchall()]


def audit(conn):
    customers = _row_dicts(conn, """SELECT id,name,country,customer_type,
        status,notes,profile_md FROM customers
        WHERE COALESCE(merged_into,'')=''""")
    prospects = _row_dicts(conn, """SELECT id,company_name,company_type,
        buyer_fit,buyer_fit_reason,description,crm_customer_id
        FROM prospect_candidates""")
    drafts = _row_dicts(conn, """SELECT id,customer_id,status,approval_status,
        review_held_at,subject,body_text FROM email_outbox
        WHERE status IN ('draft','awaiting_approval','approved','scheduled')
           OR approval_status='awaiting_approval'""")
    by_customer = {}
    for mail in drafts:
        by_customer.setdefault(mail["customer_id"], []).append(mail)
    findings = []
    for customer in customers:
        cid = customer["id"]
        role = ROLE.customer_role(conn, cid, customer)
        if not role["equipment_only"]:
            continue
        old = str(customer.get("profile_md") or "")
        label = str(customer.get("customer_type") or "")
        old_label = re.search(
            r"官网行业分类[^\n]{0,65}(masterbatch|compounder)", old, re.I)
        stale = bool(old_label or label.casefold() in _MACHINE_TYPE)
        affected = [
            {"email_id": mail["id"], "subject": (mail["subject"] or "")[:150],
             "status": mail["status"], "held": bool(mail["review_held_at"])}
            for mail in by_customer.get(cid, [])
            if _GRADE.search((mail["subject"] or "")+" "+(mail["body_text"] or ""))
               or re.search(r"masterbatch|compound",mail["subject"] or "",re.I)
        ]
        if not stale and not affected and label in ("工业设备供应商", ROLE.EQUIPMENT_TYPE):
            continue
        findings.append({
            "kind": "customer",
            "id": cid, "name": customer["name"],
            "country": customer["country"],
            "machine_type": label or "(unset)",
            "old_automatic_type": old_label.group(1) if old_label else None,
            "proposed_business": ROLE.EQUIPMENT_TYPE,
            "stale_auto_label": stale,
            "email_drafts_for_review": affected,
            "status": ("reclassified_review_held"
                       if label in ("工业设备供应商",ROLE.EQUIPMENT_TYPE)
                       and all(x["held"] for x in affected)
                       else "needs_review"),
            "evidence_cues": role.get("equipment_cues", [])[:6],
            "priority": "P1" if affected else "P2",
        })
    for prospect in prospects:
        raw = " ".join(str(prospect.get(k) or "") for k in (
            "company_name", "description", "buyer_fit_reason"
        ))
        if (ROLE.is_equipment_only(raw)
                and (str(prospect.get("company_type") or "").casefold() in _MACHINE_TYPE
                     or str(prospect.get("buyer_fit") or "")=="target_buyer")):
            findings.append({
                "kind": "prospect_candidate",
                "id": prospect["id"], "name": prospect["company_name"],
                "crm_customer_id": prospect["crm_customer_id"],
                "machine_type": prospect["company_type"],
                "buyer_fit": prospect["buyer_fit"],
                "proposed_business": ROLE.EQUIPMENT_TYPE,
                "status": "needs_review", "priority": "P2",
                "evidence_cues": ROLE.equipment_cues(raw)[:6],
            })
    findings.sort(key=lambda x: (
        0 if x["priority"]=="P1" else 1, str(x["kind"]), str(x["id"])))
    return {
        "version": VERSION,
        "generated_at_beijing": (dt.datetime.now(
            dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")),
        "coverage": {
            "customers": len(customers),
            "prospect_candidates": len(prospects),
            "active_email_drafts": len(drafts),
        },
        "findings": findings,
    }


def markdown(report):
    cov = report["coverage"]
    items = report["findings"]
    lines = [
        "# CRM 企业业务身份误判巡检",
        "",
        f"扫描时间（北京）：{report['generated_at_beijing']}",
        f"扫描覆盖：客户 {cov['customers']}；潜客候选 {cov['prospect_candidates']}；"
        f"活动邮件 {cov['active_email_drafts']}。",
        f"疑似需要核对：{len(items)} 条（只读报告，未批量修改客户或邮件）。",
        "",
        "| 优先级 | 对象 | 企业 | 当前身份/分类 | 修正建议 | 处理状态 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in items:
        label = str(item.get("machine_type") or "").replace("|", "/")
        if item.get("old_automatic_type"):
            label += "（旧机器识别："+str(item["old_automatic_type"])+"）"
        title = str(item.get("name") or "").replace("|", "/")
        lines.append(
            f"| {item['priority']} | {item['kind']} {item['id']} | {title} | "
            f"{label} | 工业设备供应商；核实是否兼营助剂 | {item['status']} |")
        for mail in item.get("email_drafts_for_review", []):
            lines.append(
                f"| {item['priority']} | {mail['email_id']} | 同上 | "
                f"{mail['subject'].replace('|','/')} | 核对后重写/撤回 | "
                f"{'已暂停审核' if mail['held'] else '待处理'} |")
    if not items:
        lines.append("| — | — | 无 | — | — | — |")
    lines += [
        "",
        "## 口径",
        "",
        "- 仅使用 CRM 已有企业描述与官方研究证据；未调用外部搜索或发送。",
        "- 设备供应商服务的 plastics/masterbatch 行业不能证明其自身生产母粒或采购抗氧剂。",
        "- 兼营化学品/确实生产母粒的企业不会仅因设备关键词被降级。",
        "- 历史研究原文和已发送记录保持完整；扫描建议不自动取消任何邮件。",
        "",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--json-out", required=True)
    parser.add_argument("--md-out", required=True)
    args = parser.parse_args()
    uri = "file:"+str(Path(args.db).resolve())+"?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        report = audit(conn)
    finally:
        conn.close()
    Path(args.json_out).write_text(
        json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    Path(args.md_out).write_text(markdown(report), encoding="utf-8")
    print(json.dumps({"coverage":report["coverage"],
                      "finding_count":len(report["findings"]),
                      "findings":[{"id":x["id"],"name":x["name"],
                                   "priority":x["priority"],"status":x["status"]}
                                  for x in report["findings"]]},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
