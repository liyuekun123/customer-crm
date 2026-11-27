#!/usr/bin/env python3
"""Read-only HEIC/OCR inventory and auditable CRM import staging.

This tool does not create customers, change production DB or send mail.
It inventories *all* source images, keeps every OCR token with position and
confidence, and produces source-linked candidate company/contact panels.
Candidates are NOT verified facts and must not be blind-imported.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "展会联系人"
REPORT = ROOT / "customer-crm/reports/exhibition_card_import_20261113"
PRODUCTION = ROOT / "customer-crm/server/data/lanjing_crm.db"
DB = REPORT / "crm_sync_ledger.sqlite3"
OCR = REPORT / "ocr_raw.jsonl"
EMAIL = re.compile(r"(?<![\w.@])[\w.+%-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,}(?![\w.])")
WEB = re.compile(r"(?:https?://)?(?:www\.)?[a-z0-9][a-z0-9.-]+\.(?:com|net|org|in|cn|co\.[a-z]{2}|com\.[a-z]{2}|de|tr|ru|kr|jp|id|bd|br|pl|es)", re.I)
LEGAL = re.compile(
    r"\b(?:ltd\.?|limited|llc|inc\.?|corporation|corp\.?|gmbh|"
    r"chemicals?|industr(?:y|ies)|plastics?|polymers?|trading|pvt\.?|"
    r"company|co\.,?\s*ltd|s\.a\.?|s\.r\.l\.?|group|enterprise|"
    r"teknik|teknoloji|tekstil|kimya|private)\b|有限公司|株式会社|股份",
    re.I,
)
HEADER = ("公司名称", "感兴趣的产品", "负责人")
ROSTER_COLUMNS = {
    "IMG_2056.HEIC":(.20,.47,.50,.78,.79),
    "IMG_2057.HEIC":(.20,.47,.50,.78,.79),
    "IMG_2089.HEIC":(.10,.29,.61,.85,.46),
    "IMG_2090.HEIC":(.11,.31,.52,.79,.34),
    "IMG_2118.HEIC":(.21,.41,.63,.91,.43),
}
UTC = dt.timezone.utc


def now():
    return dt.datetime.now(UTC).isoformat(timespec="seconds")


def fingerprint(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True)


def namekey(x):
    return re.sub(r"[^\w\u4e00-\u9fff]", "", (x or "").casefold())


def domain(x):
    x = (x or "").strip().lower()
    if "@" in x:
        x = x.rsplit("@", 1)[-1]
    if x.startswith("http"):
        x = urlparse(x).hostname or ""
    x = x.removeprefix("www.")
    if x in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com",
             "163.com", "qq.com", "naver.com", "aol.com"):
        return ""
    return x


def records_from_ocr():
    data = {}
    with OCR.open(encoding="utf-8") as f:
        for ln in f:
            if not ln.strip():
                continue
            item = json.loads(ln)
            if item["image"] in data:
                raise ValueError("duplicate OCR result for " + item["image"])
            data[item["image"]] = item
    return data


def lines_text(lines):
    return "\n".join(
        f"[x={r['x']:.3f} y={r['y']:.3f} confidence={r['confidence']:.2f}] {r['text']}"
        for r in sorted(lines, key=lambda x: (-x["y"], x["x"]))
    )


def roster_rows(lines, image_name):
    # One page of this legacy spreadsheet can have dozens of companies.
    # Printed row numbers are only intermittently recognized, so use the
    # company column as anchors instead of merging everything between numbers.
    company_left,company_right,interest_left,interest_right,owner_left = ROSTER_COLUMNS[image_name]
    anchors = []
    for r in sorted(lines,key=lambda r:-r["y"]):
        value = r["text"].strip()
        if not (company_left <= r["x"] <= company_right and .05 < r["y"] < .95):
            continue
        if not value or value in ("公司名称","编号","CHINA PLAS","UV","AO"):
            continue
        if "@" in value or re.match(r"(?i)^(?:no|fax|tel|www\.)",value):
            continue
        if value.lower().startswith(("co., ltd", "co. , ltd", "co. ltd")) and anchors:
            anchors[-1] = dict(anchors[-1], text=anchors[-1]["text"]+" "+value)
            continue
        if len(value) < 3 or re.fullmatch(r"\d+|\W+",value):
            continue
        anchors.append(r)
    candidates = []
    for i, anchor in enumerate(anchors):
        y = anchor["y"]
        upper = (anchors[i-1]["y"] + y) / 2 if i else min(.91, y+.012)
        lower = (y + anchors[i+1]["y"]) / 2 if i + 1 < len(anchors) else max(.02, y-.012)
        block = [r for r in lines if lower < r["y"] <= upper]
        interested = [r["text"] for r in sorted(block,key=lambda r:-r["y"])
                      if interest_left <= r["x"] < interest_right and
                      not any(q in r["text"] for q in HEADER)]
        owner = [r["text"] for r in block if owner_left <= r["x"] < interest_left]
        company = anchor["text"].strip()
        if not company or len(company) > 200:
            continue
        candidates.append((f"ROSTER-{i+1:03}", company, block,
                           "产品/原始兴趣备注：" + " | ".join(interested)
                           + "；原始负责人字段：" + " | ".join(owner),
                           "roster_row_unverified"))
    return candidates


def panels(lines):
    regions = [
        ("TOP-LEFT", 0, .5, .5, 1.01),
        ("TOP-RIGHT", .5, 1.01, .5, 1.01),
        ("BOTTOM-LEFT", 0, .5, 0, .5),
        ("BOTTOM-RIGHT", .5, 1.01, 0, .5),
    ]
    out = []
    for tag,x0,x1,y0,y1 in regions:
        selected = [r for r in lines if x0 <= r["x"]+r["w"]/2 < x1
                    and y0 <= r["y"]+r["h"]/2 < y1]
        if selected:
            out.append((tag, selected))
    return out


def candidate_company(lines):
    matches = []
    for item in lines:
        line = re.sub(r"\s+", " ", item["text"]).strip()
        if not (3 <= len(line) <= 105 and LEGAL.search(line)):
            continue
        if "@" in line or "http" in line.lower() or "www." in line.lower():
            continue
        if re.search(r"\b(address|fax|telephone|email|street|road|manager|exporter of|marketing)\b",line,re.I):
            continue
        matches.append(line)
    # Ambiguous multi-card grouping must stay review-needed, not auto-picked.
    if len(matches) == 1:
        return matches[0]
    return ""


def snapshot_for(company, emails, webs, crm):
    if not crm:
        return None, None, "not_checked"
    hits = {}
    try:
        if company:
            for row in crm.execute("SELECT * FROM customers WHERE merged_into IS NULL"):
                if namekey(row["name"]) == namekey(company):
                    hits[row["id"]] = row
        for val in webs + emails:
            dom = domain(val)
            if not dom:
                continue
            for row in crm.execute("SELECT * FROM customers WHERE domain=? AND merged_into IS NULL", (dom,)):
                hits[row["id"]] = row
        for email in emails:
            for row in crm.execute(
                "SELECT c.* FROM customers c JOIN contacts t ON t.customer_id=c.id "
                "WHERE lower(t.email)=? AND c.merged_into IS NULL", (email.lower(),)
            ):
                hits[row["id"]] = row
        if len(hits) != 1:
            return None, None, "ambiguous_multiple" if hits else "not_found"
        row = list(hits.values())[0]
        contacts = [dict(r) for r in crm.execute("SELECT * FROM contacts WHERE customer_id=?", (row["id"],))]
        return row["id"], dump({"customer": dict(row), "contacts": contacts}), "matched_readonly"
    except sqlite3.Error as exc:
        return None,None,"lookup_error:"+str(exc)[:120]


def connect():
    REPORT.mkdir(parents=True, exist_ok=True)
    db=sqlite3.connect(DB)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS images (
      image_name TEXT PRIMARY KEY, sequence INTEGER NOT NULL, source_path TEXT,
      source_sha256 TEXT, source_bytes INTEGER, source_created_at TEXT,
      source_modified_at TEXT, inventoried_at TEXT, ocr_status TEXT,
      ocr_lines INTEGER, raw_ocr_json TEXT, ocr_error TEXT);
    CREATE TABLE IF NOT EXISTS entities (
      entity_key TEXT PRIMARY KEY, sequence INTEGER, image_name TEXT,
      region TEXT, extraction_method TEXT, company_name_ocr TEXT,
      source_text_with_positions TEXT, company_note_ocr TEXT,
      emails_json TEXT, websites_json TEXT, candidate_contact_json TEXT,
      review_status TEXT, review_reason TEXT, proposed_crm_customer_id TEXT,
      crm_match_method TEXT, crm_original_before_json TEXT,
      crm_customer_id TEXT, crm_contact_ids_json TEXT, sync_status TEXT,
      sync_reason TEXT, synced_at TEXT,
      FOREIGN KEY (image_name) REFERENCES images(image_name));
    CREATE TABLE IF NOT EXISTS sync_attempts (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      entity_key TEXT, attempted_at TEXT NOT NULL, request_method TEXT,
      request_url TEXT, request_json TEXT, http_status INTEGER,
      crm_raw_response_json TEXT, crm_customer_id TEXT,
      crm_contact_ids_json TEXT, outcome TEXT, failure_reason TEXT);
    CREATE TABLE IF NOT EXISTS state_log (
      id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT, event TEXT,
      details_json TEXT);
    """)
    return db


def build():
    ocr=records_from_ocr()
    crm=None
    if PRODUCTION.exists():
        crm=sqlite3.connect("file:"+str(PRODUCTION)+"?mode=ro",uri=True)
        crm.row_factory=sqlite3.Row
    db=connect()
    # Rebuild only provisional rows; never replace rows already sent or
    # associated with a CRM write, preserving their original audit chain.
    db.execute("DELETE FROM entities WHERE sync_status='not_submitted'")
    totals={"images":0,"ocr_lines":0,"entities":0,"with_email":0,
            "found_crm_match":0,"roster_rows":0,"no_named_company":0}
    source_files=sorted(SOURCE.glob("*.HEIC"),key=lambda p:int(re.search(r"\d+",p.stem).group()))
    for seq,path in enumerate(source_files,1):
        item=ocr.get(path.name)
        s=path.stat()
        source_hash=fingerprint(path)
        create_time=getattr(s,"st_birthtime",s.st_mtime)
        created=dt.datetime.fromtimestamp(create_time,UTC).isoformat()
        modified=dt.datetime.fromtimestamp(s.st_mtime,UTC).isoformat()
        db.execute("""INSERT INTO images VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(image_name) DO UPDATE SET source_path=excluded.source_path,
          source_sha256=excluded.source_sha256,source_bytes=excluded.source_bytes,
          ocr_status=excluded.ocr_status,ocr_lines=excluded.ocr_lines,
          raw_ocr_json=excluded.raw_ocr_json,ocr_error=excluded.ocr_error""",
          (path.name,seq,str(path.resolve()),source_hash,s.st_size,created,
           modified,now(),(item or {}).get("status","not_extracted"),
           len((item or {}).get("lines",[])),dump(item) if item else None,
           (item or {}).get("error")))
        totals["images"]+=1
        if not item:
            continue
        lines=item.get("lines",[])
        totals["ocr_lines"]+=len(lines)
        is_roster=path.name in ROSTER_COLUMNS
        segments=(roster_rows(lines,path.name) if is_roster else
                  [(tag,candidate_company(rows),rows,"","quadrant_unverified")
                   for tag,rows in panels(lines)])
        for tag,company,rows,note,method in segments:
            key=path.stem+"--"+tag
            texts=[r["text"] for r in rows]
            emails=sorted(set(e.lower() for txt in texts for e in EMAIL.findall(txt)))
            webs=sorted(set(v.lower() for txt in texts for v in WEB.findall(txt)
                            if not re.search(r"\.(?:jpeg|png|jpg|heic)$",v,re.I)))
            if is_roster:
                totals["roster_rows"]+=1
            if emails:
                totals["with_email"]+=1
            if not company:
                totals["no_named_company"]+=1
            cm_id,snapshot,match_method=snapshot_for(company,emails,webs,crm)
            if cm_id:
                totals["found_crm_match"]+=1
            review="needs_visual_review"
            reason=("source is multi-company printed roster, OCR row needs confirmation"
                    if is_roster else
                    "quadrant is provisional: card boundaries, names, notes and handwritten text require visual review")
            if not company:
                reason+="; legal company name not unambiguously identified"
            db.execute("""INSERT INTO entities(
              entity_key,sequence,image_name,region,extraction_method,company_name_ocr,
              source_text_with_positions,company_note_ocr,emails_json,websites_json,
              candidate_contact_json,review_status,review_reason,
              proposed_crm_customer_id,crm_match_method,crm_original_before_json,
              sync_status,sync_reason)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(entity_key) DO UPDATE SET
              source_text_with_positions=excluded.source_text_with_positions,
              emails_json=excluded.emails_json,websites_json=excluded.websites_json,
              crm_match_method=excluded.crm_match_method,
              crm_original_before_json=COALESCE(entities.crm_original_before_json,
                                                 excluded.crm_original_before_json)""",
              (key,seq,path.name,tag,method,company,lines_text(rows),note,
               dump(emails),dump(webs),dump([]),review,reason,cm_id,
               match_method,snapshot,"not_submitted","staged_only; needs verified entity/contact attribution"))
            totals["entities"]+=1
    db.execute("INSERT INTO state_log(recorded_at,event,details_json) VALUES(?,?,?)",
               (now(),"full_source_inventory_and_ocr_staging",dump(totals)))
    db.commit()
    if crm:crm.close()
    export(db)
    (REPORT/"summary.json").write_text(json.dumps(totals,ensure_ascii=False,indent=2),encoding="utf-8")
    print(dump(totals))


def export(db):
    data_sets={
      "01_图片清单.csv":("SELECT image_name,sequence,source_path,source_sha256,"
             "source_bytes,source_created_at,source_modified_at,inventoried_at,"
             "ocr_status,ocr_lines,ocr_error FROM images ORDER BY sequence"),
      "02_企业候选与同步结果.csv":("SELECT entity_key,sequence,image_name,region,"
             "extraction_method,company_name_ocr,company_note_ocr,emails_json,"
             "websites_json,review_status,review_reason,proposed_crm_customer_id,"
             "crm_match_method,crm_customer_id,crm_contact_ids_json,"
             "sync_status,sync_reason,synced_at,source_text_with_positions FROM entities ORDER BY sequence,region"),
      "03_CRM同步流水.csv":("SELECT id,entity_key,attempted_at,request_method,request_url,"
             "request_json,http_status,crm_raw_response_json,crm_customer_id,"
             "crm_contact_ids_json,outcome,failure_reason FROM sync_attempts ORDER BY id"),
    }
    for filename,query in data_sets.items():
        cur=db.execute(query)
        columns=[i[0] for i in cur.description]
        with (REPORT/filename).open("w",newline="",encoding="utf-8-sig") as f:
            writer=csv.writer(f)
            writer.writerow(columns)
            writer.writerows(cur)


if __name__=="__main__":
    if not OCR.exists():
        sys.exit("OCR results missing: "+str(OCR))
    build()
