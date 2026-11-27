#!/usr/bin/env python3
"""Merge source-linked image transcription into the append-only staging ledger.

No production CRM mutations. Existing customer/contact snapshots are read-only.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import re
import sqlite3
from pathlib import Path

import exhibition_card_ledger as L


def safe_json(x):
    return json.dumps(x,ensure_ascii=False,sort_keys=True)


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS vision_images (
      image_name TEXT PRIMARY KEY, recognized_at TEXT, image_type TEXT,
      vision_raw_json TEXT, unassigned_notes_json TEXT, errors_json TEXT,
      records_count INTEGER);
    CREATE TABLE IF NOT EXISTS vision_entities (
      entity_key TEXT PRIMARY KEY, image_name TEXT, record_index INTEGER,
      company_name TEXT, website TEXT, country TEXT, address TEXT,
      location_on_image TEXT, company_notes TEXT, interest_products TEXT,
      confidence TEXT, interpretation_issues_json TEXT,
      source_photo_sha256 TEXT, crm_existing_customer_id TEXT,
      crm_original_before_json TEXT, crm_match_method TEXT,
      review_status TEXT, sync_status TEXT, failure_or_block_reason TEXT,
      sync_time TEXT, crm_returned_customer_id TEXT,
      crm_request_raw_json TEXT, crm_response_raw_json TEXT);
    CREATE TABLE IF NOT EXISTS vision_contacts (
      contact_key TEXT PRIMARY KEY, entity_key TEXT, image_name TEXT,
      person_name TEXT, role TEXT, email TEXT, phone TEXT, mobile TEXT,
      whatsapp TEXT, wechat TEXT, notes TEXT, source_confidence TEXT,
      existing_contact_id TEXT, crm_original_contact_before_json TEXT,
      review_status TEXT, sync_status TEXT, failure_or_block_reason TEXT,
      sync_time TEXT, crm_returned_contact_id TEXT,
      crm_request_raw_json TEXT, crm_response_raw_json TEXT);
    CREATE TABLE IF NOT EXISTS ocr_emails (
      email_key TEXT PRIMARY KEY, image_name TEXT, region TEXT, ocr_email TEXT,
      source_line_json TEXT, proposed_company_name TEXT,
      existing_contact_id TEXT, source_status TEXT, sync_status TEXT,
      failure_or_block_reason TEXT);
    """)


def dump_csv(db, name, query):
    cur=db.execute(query)
    cols=[d[0] for d in cur.description]
    with (L.REPORT/name).open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.writer(f);w.writerow(cols);w.writerows(cur)


def sync():
    db=sqlite3.connect(L.DB)
    db.row_factory=sqlite3.Row
    initialize(db)
    crm=sqlite3.connect("file:"+str(L.PRODUCTION)+"?mode=ro",uri=True)
    crm.row_factory=sqlite3.Row
    dates=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    # Replace only unsent, previously generated model candidates; synced
    # identities/requests must never be silently wiped by a rebuild.
    db.execute("DELETE FROM vision_contacts WHERE sync_status='not_submitted'")
    db.execute("DELETE FROM vision_entities WHERE sync_status='not_submitted'")
    counters={"vision_images":0,"vision_records":0,"vision_contacts":0,
              "vision_existing_crm_matches":0,"vision_existing_contact_matches":0,
              "ocr_email_candidates":0,"crm_write_attempts":0}
    for fp in sorted((L.REPORT/"vision_json").glob("IMG_*.json")):
        try:data=json.loads(fp.read_text(encoding="utf-8"))
        except Exception:continue
        img=data.get("image")
        if not img or not db.execute("SELECT 1 FROM images WHERE image_name=?",(img,)).fetchone():
            continue
        counters["vision_images"]+=1
        db.execute("""INSERT INTO vision_images VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(image_name) DO UPDATE SET
             image_type=excluded.image_type,vision_raw_json=excluded.vision_raw_json,
             unassigned_notes_json=excluded.unassigned_notes_json,
             errors_json=excluded.errors_json,records_count=excluded.records_count""",
           (img,dates,data.get("image_type"),safe_json(data),
            safe_json(data.get("unassigned_notes",[])),safe_json(data.get("issues",[])),
            len(data.get("records",[]))))
        source_hash=db.execute("SELECT source_sha256 FROM images WHERE image_name=?",(img,)).fetchone()[0]
        for idx,rec in enumerate(data.get("records",[]),1):
            key=Path(img).stem+"--VIS-"+str(idx).zfill(3)
            company=str(rec.get("company_name") or "").strip()
            website=str(rec.get("website") or "").strip()
            emails=[str(c.get("email") or "").strip().lower()
                    for c in rec.get("contacts",[]) if c.get("email")]
            cid,before,method=L.snapshot_for(company,emails,[website],crm)
            if cid:counters["vision_existing_crm_matches"]+=1
            reason=("visual transcription remains unverified; verify company/contact "
                    "association, full handwritten annotations, CRM ownership and "
                    "production bulk-import backup policy before API submission")
            db.execute("""INSERT INTO vision_entities(
              entity_key,image_name,record_index,company_name,website,country,
              address,location_on_image,company_notes,interest_products,
              confidence,interpretation_issues_json,source_photo_sha256,
              crm_existing_customer_id,crm_original_before_json,crm_match_method,
              review_status,sync_status,failure_or_block_reason)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(entity_key) DO UPDATE SET
              company_name=excluded.company_name,website=excluded.website,
              country=excluded.country,address=excluded.address,
              company_notes=excluded.company_notes,
              interest_products=excluded.interest_products,
              interpretation_issues_json=excluded.interpretation_issues_json,
              crm_existing_customer_id=excluded.crm_existing_customer_id,
              crm_original_before_json=COALESCE(
                 vision_entities.crm_original_before_json,excluded.crm_original_before_json)""",
              (key,img,idx,company,website,rec.get("country"),rec.get("address"),
               rec.get("location_on_image"),rec.get("company_notes"),
               rec.get("interest_products"),rec.get("confidence"),
               safe_json(rec.get("issues",[])),source_hash,cid,before,method,
               "needs_source_check","not_submitted",reason))
            counters["vision_records"]+=1
            for j,c in enumerate(rec.get("contacts",[]),1):
                email=str(c.get("email") or "").strip().lower()
                existing=None; original=None
                if email:
                    rows=crm.execute("SELECT * FROM contacts WHERE lower(email)=?",(email,)).fetchall()
                    if len(rows)==1:
                        existing=rows[0]["id"];original=safe_json(dict(rows[0]))
                        counters["vision_existing_contact_matches"]+=1
                contact_key=key+"--CONTACT-"+str(j).zfill(2)
                db.execute("""INSERT INTO vision_contacts(
                   contact_key,entity_key,image_name,person_name,role,email,phone,
                   mobile,whatsapp,wechat,notes,source_confidence,
                   existing_contact_id,crm_original_contact_before_json,
                   review_status,sync_status,failure_or_block_reason)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(contact_key) DO UPDATE SET
                     person_name=excluded.person_name,role=excluded.role,
                     email=excluded.email,phone=excluded.phone,
                     mobile=excluded.mobile,notes=excluded.notes,
                     existing_contact_id=excluded.existing_contact_id,
                     crm_original_contact_before_json=COALESCE(
                     vision_contacts.crm_original_contact_before_json,
                     excluded.crm_original_contact_before_json)""",
                   (contact_key,key,img,c.get("name"),c.get("role"),
                    email,c.get("phone"),c.get("mobile"),c.get("whatsapp"),
                    c.get("wechat"),c.get("notes"),c.get("confidence"),
                    existing,original,"needs_source_check","not_submitted",reason))
                counters["vision_contacts"]+=1

    # Inventory every OCR email from every photo independently of model
    # completion. These are *clues* only; visual spelling and ownership matter.
    db.execute("DELETE FROM ocr_emails")
    for entity in db.execute("SELECT * FROM entities ORDER BY sequence,region").fetchall():
        try:emails=json.loads(entity["emails_json"])
        except Exception:emails=[]
        for email in emails:
            hit=crm.execute("SELECT * FROM contacts WHERE lower(email)=?",(email.lower(),)).fetchall()
            existing=hit[0]["id"] if len(hit)==1 else None
            key=entity["entity_key"]+"--"+email
            db.execute("""INSERT OR IGNORE INTO ocr_emails
             (email_key,image_name,region,ocr_email,source_line_json,
              proposed_company_name,existing_contact_id,source_status,
              sync_status,failure_or_block_reason)
             VALUES(?,?,?,?,?,?,?,?,?,?)""",
             (key,entity["image_name"],entity["region"],email,
              entity["source_text_with_positions"],entity["company_name_ocr"],existing,
              "ocr_only_unverified","not_submitted",
              "Email text/associated company not independently confirmed from source image"))
            counters["ocr_email_candidates"]+=1
    db.execute("INSERT INTO state_log(recorded_at,event,details_json) VALUES(?,?,?)",
               (dates,"vision_staging_import_no_crm_mutation",safe_json(counters)))
    db.commit()
    dump_csv(db,"04_视觉解析企业.csv","""SELECT entity_key,image_name,record_index,
            company_name,website,country,address,location_on_image,
            company_notes,interest_products,confidence,interpretation_issues_json,
            source_photo_sha256,crm_existing_customer_id,
            crm_match_method,review_status,sync_status,failure_or_block_reason,
            crm_returned_customer_id,sync_time,crm_request_raw_json,
            crm_response_raw_json
            FROM vision_entities ORDER BY image_name,record_index""")
    dump_csv(db,"05_视觉解析联系人.csv","""SELECT contact_key,entity_key,image_name,
            person_name,role,email,phone,mobile,whatsapp,wechat,notes,
            source_confidence,existing_contact_id,review_status,sync_status,
            failure_or_block_reason,crm_returned_contact_id,sync_time,
            crm_request_raw_json,crm_response_raw_json
            FROM vision_contacts ORDER BY image_name,entity_key,contact_key""")
    dump_csv(db,"06_全量OCR邮箱线索.csv","""SELECT email_key,image_name,region,ocr_email,
            proposed_company_name,existing_contact_id,source_status,
            sync_status,failure_or_block_reason,source_line_json
            FROM ocr_emails ORDER BY image_name,region""")
    summary=json.loads((L.REPORT/"summary.json").read_text(encoding="utf-8"))
    summary.update(counters)
    summary["crm_write_attempts"]=db.execute("SELECT COUNT(*) FROM sync_attempts").fetchone()[0]
    (L.REPORT/"summary.json").write_text(json.dumps(summary,indent=2,ensure_ascii=False),encoding="utf-8")
    crm.close();db.close()
    print(safe_json(summary))


if __name__=="__main__":
    sync()
