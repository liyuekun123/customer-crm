#!/usr/bin/env python3
"""Integrity/progress audit of the local exhibition import staging ledger."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path

import exhibition_card_ledger as L


def main():
    db=sqlite3.connect(L.DB)
    db.row_factory=sqlite3.Row
    src=list(L.SOURCE.glob("*.HEIC"))
    known={r["image_name"]:r for r in db.execute("SELECT * FROM images")}
    vision={}
    errors=[]
    counts=Counter()
    for p in sorted((L.REPORT/"vision_json").glob("IMG_*.json")):
        try: r=json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append(p.name+": invalid JSON "+str(e));continue
        if r.get("image")!=p.stem+".HEIC":
            errors.append(p.name+": image name mismatch");continue
        if p.stem+".HEIC" not in known:
            errors.append(p.name+": no source inventory");continue
        vision[r["image"]]=r
        counts["vision_records"]+=len(r.get("records",[]))
        counts["vision_contacts"]+=sum(len(t.get("contacts",[])) for t in r.get("records",[]))
        counts["unassigned_notes"]+=len(r.get("unassigned_notes",[]))
        counts["possible_transcription_issues"]+=sum(len(t.get("issues",[])) for t in r.get("records",[]))
        counts["visual_named_source_records"]+=sum(bool(t.get("company_name","").strip()) for t in r.get("records",[]))
    file_names={x.name for x in src}
    if len(known)!=len(src) or set(known)!=file_names:
        errors.append("inventory count/path mismatch")
    for x in known.values():
        if x["ocr_status"]!="ocr_extracted":
            errors.append(x["image_name"]+": raw OCR missing/failed")
        if not x["source_sha256"] or len(x["source_sha256"])!=64:
            errors.append(x["image_name"]+": source SHA-256 missing")
    counts["sources"]=len(src)
    counts["inventoried"]=len(known)
    counts["ocr_extracted"]=sum(x["ocr_status"]=="ocr_extracted" for x in known.values())
    counts["ocr_lines"]=sum(x["ocr_lines"] or 0 for x in known.values())
    counts["visual_completed"]=len(vision)
    counts["visual_outstanding"]=len(src)-len(vision)
    counts["staged_visual_records"]=db.execute("SELECT COUNT(*) FROM vision_entities").fetchone()[0]
    counts["staged_visual_contacts"]=db.execute("SELECT COUNT(*) FROM vision_contacts").fetchone()[0]
    counts["crm_sync_attempts"]=db.execute("SELECT COUNT(*) FROM sync_attempts").fetchone()[0]
    counts["crm_visual_entities_success"]=db.execute(
        "SELECT COUNT(*) FROM vision_entities WHERE sync_status='succeeded'").fetchone()[0]
    counts["crm_visual_contacts_success"]=db.execute(
        "SELECT COUNT(*) FROM vision_contacts WHERE sync_status='succeeded'").fetchone()[0]
    counts["ocr_email_clues"]=db.execute("SELECT COUNT(*) FROM ocr_emails").fetchone()[0]
    counts["staging_integrity"]=db.execute("PRAGMA integrity_check").fetchone()[0]
    if counts["staging_integrity"]!="ok":
        errors.append("ledger SQLite integrity_check failed")
    if counts["staged_visual_records"]>counts["vision_records"]:
        errors.append("staged records exceed all visual source records")
    if counts["staged_visual_contacts"]>counts["vision_contacts"]:
        errors.append("staged contacts exceed all visual source contacts")
    for r in db.execute("SELECT entity_key,image_name FROM vision_entities"):
        if r["image_name"] not in vision:
            errors.append(r["entity_key"]+": orphan visual entity")
    for r in db.execute("SELECT contact_key,entity_key FROM vision_contacts"):
        if not db.execute("SELECT 1 FROM vision_entities WHERE entity_key=?",(r["entity_key"],)).fetchone():
            errors.append(r["contact_key"]+": orphan contact")
    plan_path=L.REPORT/"07_去重汇总_待导入计划.jsonl"
    proposed=sum(1 for line in plan_path.open(encoding="utf-8") if line.strip()) if plan_path.exists() else 0
    daily_table=bool(db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_company_import'"
    ).fetchone())
    imported=(db.execute("SELECT COUNT(*) FROM daily_company_import WHERE status='succeeded'")
              .fetchone()[0] if daily_table else 0)
    counted=(db.execute(
        "SELECT COUNT(*) FROM daily_company_import WHERE counted_for_day=1"
    ).fetchone()[0] if daily_table else 0)
    counts["provisional_unique_company_candidates"]=proposed
    counts["fully_synced_company_groups"]=imported
    counts["company_groups_counted_against_daily_quota"]=counted
    summary={"counts":dict(counts),"errors":errors,
             "safe_to_claim_full_visual_completion":counts["visual_outstanding"]==0 and not errors,
             "safe_to_claim_crm_synced":(
                 proposed>0 and imported==proposed
                 and counts["visual_outstanding"]==0 and not errors)}
    (L.REPORT/"integrity_report.json").write_text(
        json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(summary,ensure_ascii=False))
    db.close()
    if errors:
        raise SystemExit(1)


if __name__=="__main__":main()
