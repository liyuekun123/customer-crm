#!/usr/bin/env python3
"""Import at most 10 archived exhibition companies per Beijing calendar day.

Uses CRM's own loopback HTTP API, never writes production SQL, never sends.
Preserves source notes, individual contacts, raw API receipts and prior CRM
snapshots in a local resumable SQLite audit journal.

Default is READ-ONLY preview. Only --execute is a production write.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import fcntl
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
import exhibition_card_ledger as L

BASE = "http://127.0.0.1:4180"
DAY_TZ = ZoneInfo("Asia/Shanghai")
PLAN = L.REPORT / "07_去重汇总_待导入计划.jsonl"
LOCK = L.REPORT / ".daily_import.lock"
DAILY_CAP = 10  # Hard ceiling, independent of CLI arguments.
HOLD_NOTE = "历史展会名片内部线索；按澜晶新客户开发，未确认采购或既往联系；等待 CRM 独立核验。"
EMAIL = re.compile(r"^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$")
EMAIL_PARTS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def j(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stamp():
    return dt.datetime.now(DAY_TZ).isoformat(timespec="seconds")


def today():
    return dt.datetime.now(DAY_TZ).date().isoformat()


def connect():
    db = sqlite3.connect(L.DB)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS daily_company_import (
      batch_key TEXT PRIMARY KEY,
      company_name TEXT NOT NULL,
      first_day_beijing TEXT,
      last_day_beijing TEXT,
      counted_day_beijing TEXT,
      started_at TEXT,
      updated_at TEXT,
      status TEXT NOT NULL,
      counted_for_day INTEGER NOT NULL DEFAULT 0,
      customer_id TEXT,
      owner_user_id TEXT,
      original_crm_full_json TEXT,
      company_request_json TEXT,
      company_response_json TEXT,
      contact_ids_json TEXT,
      source_entity_keys_json TEXT,
      result_reason TEXT);
    CREATE TABLE IF NOT EXISTS daily_import_runs (
      run_id TEXT PRIMARY KEY,
      day_beijing TEXT NOT NULL,
      began_at TEXT NOT NULL,
      finished_at TEXT,
      requested_cap INTEGER,
      companies_counted_before INTEGER,
      companies_counted_after INTEGER,
      outcomes_json TEXT,
      error TEXT);
    """)
    # Upgrade only the private import journal; production CRM schema stays
    # exactly as-is. A skipped item from Monday counted on Tuesday must
    # count against Tuesday's quota, not against its first attempted day.
    cols={r[1] for r in db.execute("PRAGMA table_info(daily_company_import)")}
    if "counted_day_beijing" not in cols:
        db.execute("ALTER TABLE daily_company_import ADD COLUMN counted_day_beijing TEXT")
    return db


def state(db, item, status, *, counted=None, cid=None, owner=None,
          before=None, req=None, resp=None, contacts=None, reason=None):
    key = item["batch_key"]
    row = db.execute("SELECT * FROM daily_company_import WHERE batch_key=?", (key,)).fetchone()
    created_at = row["started_at"] if row else stamp()
    day = row["first_day_beijing"] if row else today()
    cnt = (int(row["counted_for_day"]) if row else 0) if counted is None else int(counted)
    counted_day=(row["counted_day_beijing"] if row else None)
    if cnt and not counted_day:
        counted_day=today()
    vals = {
        "batch_key": key, "company_name": item["company_name"],
        "first_day_beijing": day, "last_day_beijing": today(),
        "counted_day_beijing":counted_day,
        "started_at": created_at, "updated_at": stamp(), "status": status,
        "counted_for_day": cnt,
        "customer_id": cid if cid is not None else (row["customer_id"] if row else None),
        "owner_user_id": owner if owner is not None else (row["owner_user_id"] if row else None),
        "original_crm_full_json": j(before) if before is not None else
                                    (row["original_crm_full_json"] if row else None),
        "company_request_json": j(req) if req is not None else
                                (row["company_request_json"] if row else None),
        "company_response_json": j(resp) if resp is not None else
                                 (row["company_response_json"] if row else None),
        "contact_ids_json": j(contacts) if contacts is not None else
                            (row["contact_ids_json"] if row else "[]"),
        "source_entity_keys_json": j(item.get("source_entity_keys", [])),
        "result_reason": reason if reason is not None else (row["result_reason"] if row else ""),
    }
    names=list(vals)
    db.execute(
        "INSERT INTO daily_company_import ("+",".join(names)+") VALUES ("+
        ",".join("?" for _ in names)+") ON CONFLICT(batch_key) DO UPDATE SET "+
        ",".join(f"{c}=excluded.{c}" for c in names if c not in ("batch_key","first_day_beijing","started_at")),
        list(vals.values()))
    db.commit()


def record_attempt(db, key, method, url, request_data, response, status, error):
    # Record before each actual network attempt so ambiguous timeout is traceable.
    occurred=stamp()
    raw=j(response) if response is not None else None
    http_status=response.get("_http_status") if isinstance(response,dict) else None
    cid=response.get("customer_id") if isinstance(response,dict) else None
    contact_ids=None
    if not cid:
        match=re.search(r"/api/customers/(CUS-\d+)(?:/|$)",url)
        if match:cid=match.group(1)
    if isinstance(response,dict):
        returned=response.get("id")
        if re.fullmatch(r"CON-\d+",str(returned or "")):
            contact_ids=j([returned])
        elif not cid and re.fullmatch(r"CUS-\d+",str(returned or "")):
            cid=returned
    db.execute(
        """INSERT INTO sync_attempts(entity_key,attempted_at,request_method,request_url,
           request_json,http_status,crm_raw_response_json,crm_customer_id,
           crm_contact_ids_json,outcome,failure_reason)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (key,occurred,method,url,j(request_data) if request_data is not None else None,
         http_status,raw,cid,contact_ids,status,error))
    db.commit()


class CRM:
    def __init__(self, db):
        self.db=db
        self.session=requests.Session()
        self.session.trust_env=False

    def call(self, key, method, path, payload=None, *, timeout=20):
        url=BASE+path
        started=stamp()
        try:
            response=self.session.request(
                method,url,json=payload if method in ("POST","PUT","PATCH") else None,
                timeout=timeout)
            try:data=response.json()
            except ValueError:data={"body":response.text[:4000]}
            if not isinstance(data,dict):
                data={"raw":data}
            data["_http_status"]=response.status_code
            outcome="success" if response.ok else "http_error"
            record_attempt(self.db,key,method,url,payload,data,outcome,
                           None if response.ok else j(data)[:1200])
            return data
        except requests.RequestException as exc:
            record_attempt(self.db,key,method,url,payload,None,"transport_error",
                           f"{type(exc).__name__}: {exc}"[:1000])
            raise RuntimeError(f"CRM request failed {method} {path}: {exc}") from exc

    def get(self, path):
        response=self.session.get(BASE+path,timeout=15)
        response.raise_for_status()
        return response.json()


def read_production():
    c=sqlite3.connect("file:"+str(L.PRODUCTION)+"?mode=ro",uri=True)
    c.row_factory=sqlite3.Row
    return c


def safe_url(value):
    v=str(value or "").strip()
    if not v:return None
    if not v.lower().startswith(("https://","http://")):
        v="https://"+v.removeprefix("www.")
    u=urlparse(v)
    if u.scheme not in ("http","https") or not u.hostname or " " in u.hostname:
        return None
    if "@" in u.netloc:return None
    return f"https://{u.hostname}"


def notes_text(item):
    raw=item["crm_create_payload_proposal"]["profile_md"]
    marker="EXHIBITION-ARCHIVE-ID:"+item["batch_key"]
    return marker+"\n"+raw


def hints(item):
    items=[]
    for p in item["contact_candidates"]:
        raw_mail=str(p.get("email") or "").strip()
        parts=[m for m in EMAIL_PARTS.findall(raw_mail) if EMAIL.fullmatch(m)]
        mail=parts[0] if parts else ""
        phone=(p.get("mobile") or p.get("phone") or "").strip()[:80]
        name=str(p.get("name") or "").strip()[:120]
        role=str(p.get("role") or "").strip()[:140]
        if not any((mail,phone,name and role,p.get("wechat"))):
            continue
        items.append({
            "name":name or None,"role":role or None,
            "email":mail or None,"phone":phone or None,
            "wechat":(p.get("wechat") or "")[:80] or None,
            "source_type":"unverified",
            "level":"P3",
            "notes":f"来源图片 {p['source_image']}；历史展会名片，待核验"
        })
    return items[:12]


def lead_payload(item):
    report=notes_text(item)
    if len(report)>12000:
        raise ValueError("完整历史备注超过接入报告12000字限制，不能截断或丢失")
    return {
        "company_name":item["company_name"][:200],
        "website":safe_url(item.get("website")),
        "country":(item.get("country") or "")[:100] or None,
        "notes":HOLD_NOTE+" 来源："+", ".join(item["source_images"]),
        "idempotency_key":item["batch_key"],
        "initial_research":{
            "business_type":"历史展会档案转录的未核验企业",
            "research_report":report,
            "researched_on":today(),
            "contact_hints":hints(item),
        },
    }


def company_owner(cid, prod):
    row=prod.execute(
        "SELECT id,owner_user_id,name,merged_into FROM customers WHERE id=?",(cid,)).fetchone()
    if not row:return None
    if row["merged_into"]:return None
    return dict(row)


def find_global_contact(email, prod):
    return [dict(x) for x in prod.execute(
        "SELECT id,customer_id,name,email FROM contacts WHERE lower(trim(email))=?",
        (email.lower(),)).fetchall()]


def existing_contact(candidate, customers):
    email=(candidate.get("email") or "").strip().lower()
    name=(candidate.get("name") or "").strip().casefold()
    phones={str(candidate.get(k) or "").strip() for k in ("phone","mobile")}
    phones.discard("")
    for row in customers:
        if email and email==(row.get("email") or "").strip().lower():
            return row["id"]
        if name and name==(row.get("name") or "").strip().casefold():
            if phones.intersection({
                (row.get("phone") or "").strip(),
                (row.get("whatsapp") or "").strip(),
            }):
                return row["id"]
            if not email and not phones and (candidate.get("role") or "").strip().casefold()==(row.get("role") or "").strip().casefold():
                return row["id"]
    return None


def update_entity_receipts(db,item,cid,result,status):
    for key in item.get("source_entity_keys",[]):
        db.execute(
            """UPDATE vision_entities SET crm_returned_customer_id=?,
              sync_status=?,sync_time=?,crm_response_raw_json=?,
              failure_or_block_reason=? WHERE entity_key=?""",
            (cid,status,stamp(),j(result),None if status=="succeeded" else
             "本地数据或联系人尚有待核对项目",key))
    db.commit()


def update_contact_receipt(db,contact_key,cid,status,result,reason):
    db.execute(
        """UPDATE vision_contacts SET crm_returned_contact_id=?,
           sync_status=?,sync_time=?,crm_response_raw_json=?,
           failure_or_block_reason=? WHERE contact_key=?""",
        (cid,status,stamp(),j(result) if result is not None else None,reason,
         contact_key))
    db.commit()


def daily_count(db, day):
    return db.execute(
        "SELECT COUNT(*) FROM daily_company_import WHERE counted_day_beijing=? AND counted_for_day=1",
        (day,)).fetchone()[0]


def plan_items():
    return [json.loads(x) for x in PLAN.read_text(encoding="utf-8").splitlines() if x.strip()]


def duplicate_risk(items):
    """Avoid automatically creating alias/compound names as new legal bodies."""
    blocked=set()
    flagged=L.REPORT/"10_跨图片疑似重复企业.csv"
    if flagged.exists():
        with flagged.open(encoding="utf-8-sig",newline="") as f:
            for row in csv.DictReader(f):
                a=row.get("企业1键");b=row.get("企业2键")
                reason=row.get("疑似重复原因")
                if reason in ("same_domain","very_close_name"):
                    blocked.update(x for x in (a,b) if x)
                elif reason=="subname" and a and b:
                    names={x["batch_key"]:x["company_name"] for x in items}
                    if a in names and b in names:
                        blocked.add(min((a,b),key=lambda k:len(names[k])))
    for item in items:
        company=item["company_name"]
        # A paper roster may contain a shorthand that also occurs on a
        # fully printed card; never prematurely invent a second entity.
        if (len(company.split())==1 and len(company)<15
                and not item.get("website") and not item["contact_candidates"]):
            blocked.add(item["batch_key"])
        canon=re.sub(r"[^a-z0-9]","",company.lower())
        if len(canon)<12:
            continue
        pieces=[]
        for other in items:
            if other["batch_key"]==item["batch_key"]:
                continue
            # A scanned roster and its corresponding cards are often several
            # IMG numbers apart, not in the same photo. Consider neighboring
            # archived pages when detecting an accidental concatenation of
            # two independent company names (e.g. ISOLAGO + COMPONIT).
            same_photo=bool(set(item["source_images"]).intersection(other["source_images"]))
            near_photo=any(
                abs(int(re.search(r"\d+",x).group())-
                    int(re.search(r"\d+",y).group()))<=20
                for x in item["source_images"] for y in other["source_images"])
            if not (same_photo or near_photo):
                continue
            other_norm=re.sub(r"[^a-z0-9]","",other["company_name"].lower())
            if 6<=len(other_norm)<len(canon) and other_norm in canon:
                pieces.append(other_norm)
        if len(set(pieces))>=2:
            blocked.add(item["batch_key"])
    return blocked


def check_server():
    session=requests.Session();session.trust_env=False
    r=session.get(BASE+"/api/health",timeout=10)
    r.raise_for_status()
    response=r.json()
    if not response.get("ok"):raise RuntimeError("CRM health not OK")
    if Path(response.get("db") or "").resolve()!=L.PRODUCTION.resolve():
        raise RuntimeError("CRM service target is NOT expected Lanjing production database")
    schema=session.get(BASE+"/openapi.json",timeout=10).json()
    # Explicit safeguard: archival profile append must never promote research.
    prop=schema.get("components",{}).get("schemas",{}).get("ProfileIn",{}).get("properties",{})
    if "preserve_status" not in prop:
        raise RuntimeError("Service not updated with preserve_status; cannot archive safely")
    return True


def mark_pending(db,item,reason):
    previous=db.execute(
        "SELECT counted_for_day,customer_id FROM daily_company_import WHERE batch_key=?",
        (item["batch_key"],)).fetchone()
    if previous and previous["counted_for_day"]:
        state(db,item,"partial",reason=reason)
    else:
        state(db,item,"skipped",reason=reason)


def prepare_one(db, crm, prod, item, risky):
    """CRM-supported preview/owner/duplicate checks, without POST."""
    if not item.get("source_entity_keys"):
        return None,"导入计划缺少图片来源企业键，请重新运行 import_plan"
    if len(item["company_name"].strip())<5:
        return None,"公司名称过短或不清晰，不能自动建档"
    if not item["source_images"]:
        return None,"没有可追溯的原始图片"
    if item["batch_key"] in risky:
        return None,"历史清单简称或跨照片企业名疑似重复；为避免错误新建，留在待核对队列"
    if any("conflicting website domains" in x for x in item["review_flags"]):
        return None,"同名企业有多个互相冲突的官网，需要核对主体"
    if any("multiple existing CRM customers" in x for x in item["review_flags"]):
        return None,"同名企业命中多个CRM客户，不能擅自合并"
    candidates=item.get("possible_existing_crm_candidates",[])
    if item.get("existing_crm_customer_id"):
        cid=item["existing_crm_customer_id"]
    else:
        cid=None
        if candidates:
            strong=[x for x in candidates if x["reason"] in
                    ("same_website_domain","same_canonical_name")]
            if len(candidates)!=1 or len(strong)!=1:
                return None,"疑似已有CRM客户但无法唯一确认："+j(candidates)[:650]
            cid=strong[0]["id"]
    website=safe_url(item.get("website"))
    try:
        # This is a real read-only CRM service dedup preview, in addition to
        # the non-authoritative static matching in the local plan.
        params={"name":item["company_name"]}
        if website:params["website"]=website
        r=crm.session.get(BASE+"/api/intake/preview",params=params,timeout=12)
        if r.status_code!=200:
            return None,f"CRM查重预检HTTP {r.status_code}: {r.text[:400]}"
        preview=r.json()
        other=preview.get("existing_customer_id")
        if cid and other and cid!=other:
            return None,f"图片匹配{cid}与CRM在线预检{other}冲突"
        cid=cid or other
    except Exception as exc:
        return None,f"CRM查重预检失败：{exc}"
    if cid:
        row=company_owner(cid,prod)
        if not row:
            return None,f"已有客户{cid}不存在或已合并"
        if row["owner_user_id"]!="usr_alex":
            return None,f"已有客户{cid}属于其他CRM员工，不越权修改"
        return {"customer_id":cid,"existing":True},None
    return {"customer_id":None,"existing":False},None


def do_one(db, crm, prod, item, details):
    key=item["batch_key"]
    cid=details["customer_id"]
    company_response=None
    before=None
    if cid:
        before=crm.get("/api/customers/"+cid+"/full")
        state(db,item,"in_progress",before=before,cid=cid,
              owner="usr_alex",reason="已有企业，准备追加历史展会备注")
    else:
        # When client times out after server commit, stable idempotency key
        # prevents re-creating the company on the next run.
        request=lead_payload(item)
        state(db,item,"in_progress",req=request,
              reason="已核对来源与公司名称，待CRM接入接口提交")
        company_response=crm.call(key,"POST","/api/intake/quick",request)
        if company_response.get("_http_status") not in (200,201):
            raise RuntimeError("新客户接入失败："+j(company_response)[:600])
        if company_response.get("status") in ("possible_duplicate","pending","rejected"):
            raise RuntimeError("接入状态不是正式客户："+j(company_response)[:600])
        cid=company_response.get("customer_id")
        if not (isinstance(cid,str) and re.fullmatch(r"CUS-\d+",cid)):
            raise RuntimeError("CRM未返回正式客户编号："+j(company_response)[:600])
        row=company_owner(cid,prod)
        if not row or row["owner_user_id"]!="usr_alex":
            raise RuntimeError("CRM新建客户归属不符，停止联系人同步："+cid)
        before=crm.get("/api/customers/"+cid+"/full")
        state(db,item,"company_recorded",cid=cid,owner="usr_alex",counted=1,
              before=before,req=request,resp=company_response,
              reason="CRM已返回客户编号，待逐人核验和保存联系人")
    marker="EXHIBITION-ARCHIVE-ID:"+key
    full=crm.get("/api/customers/"+cid+"/full")
    profile=str(full.get("profile_markdown") or "")
    if marker not in profile:
        request={
            "mode":"append",
            "heading":"历史展会名片归档："+key,
            "markdown":notes_text(item),
            "preserve_status":True,
            "reason":"历史展会资料转录，不属于已证实的采购或已完成的官网背调",
        }
        response=crm.call(key,"PUT",f"/api/customers/{cid}/profile",request)
        if response.get("_http_status")!=200 or response.get("ok") is not True:
            raise RuntimeError("历史备注追加失败："+j(response)[:600])
        after=crm.get("/api/customers/"+cid+"/full")
        if marker not in str(after.get("profile_markdown") or ""):
            raise RuntimeError("历史备注写入后未能读取对应归档标记")
    if company_response is None:
        company_response={"ok":True,"status":"existing_profile_appended","customer_id":cid}
    state(db,item,"company_recorded",cid=cid,counted=1,owner="usr_alex",
          before=before,resp=company_response,
          reason="已确认CRM内存在完整历史归档标记，准备同步联系人")

    contact_ids=[]
    problems=[]
    for entry in item["contact_candidates"]:
        person_key=entry["source_contact_key"]
        current=crm.get(f"/api/customers/{cid}/full")
        persons=current.get("contacts") or []
        old_id=existing_contact(entry,persons)
        if old_id:
            contact_ids.append(old_id)
            update_contact_receipt(db,person_key,old_id,"existing",
                                  {"status":"existing","contact_id":old_id,
                                   "customer_id":cid},None)
            continue
        source_emails=str(entry.get("email") or "").strip()
        addresses=list(dict.fromkeys(
            e.lower() for e in EMAIL_PARTS.findall(source_emails)
            if EMAIL.fullmatch(e)))
        email=addresses[0] if addresses else ""
        if source_emails and not addresses:
            # A contact may still be safely recorded by name and telephone;
            # preserve the unreadable email string verbatim in private notes.
            email=""
        if email:
            global_matches=find_global_contact(email,prod)
            other=[x for x in global_matches if x["customer_id"]!=cid]
            if other:
                problem=person_key+":邮箱已经在其他客户名下 "+",".join(x["customer_id"] for x in other)
                problems.append(problem)
                update_contact_receipt(db,person_key,None,"conflict",None,problem)
                continue
        contact_name=str(entry.get("name") or "").strip()[:120]
        role=str(entry.get("role") or "").strip()[:140]
        mobile=str(entry.get("mobile") or "").strip()
        phone=str(entry.get("phone") or "").strip()
        wechat=str(entry.get("wechat") or "").strip()
        if not any((email,phone,mobile,wechat,contact_name and role)):
            problems.append(person_key+":无可靠联系人身份或联系方式")
            update_contact_receipt(db,person_key,None,"needs_review",None,
                                   "无可靠联系人身份或联系方式，原文保存在企业归档")
            continue
        original_note="\n".join([
           "历史展会名片（仅内部线索，未独立核验）；来源："+entry["source_image"],
           "源联系人键："+person_key,
           "原照片联系人备注："+str(entry.get("original_notes") or ""),
           "原始邮箱全部字符串："+source_emails,
           "其他邮箱（未单独核验，未发信）："+", ".join(addresses[1:]),
           "原始固定电话："+phone,"原始手机："+mobile,
           "原始微信："+wechat,
           "名片原始识别置信度："+str(entry.get("confidence") or ""),
        ])
        request={
           "name":contact_name or None,"role":role or None,
           "email":email or None,"phone":(mobile or phone)[:80] or None,
           "whatsapp":(entry.get("whatsapp") or "")[:80] or None,
           "wechat":wechat[:80] or None,
           "email_type":"named" if contact_name else "general",
           "email_status":"unverified",
           # Unverified contact != an explicit recipient opt-out. The CRM
           # Worker still requires independent MX/identity/restriction checks
           # and human approval before ANY outbound mail can be sent.
           "is_primary":0,"is_fallback":0,"is_do_not_send":0,
           "notes":original_note,
           "reason":"历史展会名片联系人逐条导入，待公司/邮箱及岗位独立核验",
        }
        # Retain the actual request against each source contact; no double
        # insert on retries because we re-read the CRM contacts above.
        db.execute("UPDATE vision_contacts SET crm_request_raw_json=? WHERE contact_key=?",
                   (j(request),person_key))
        db.commit()
        response=crm.call(person_key,"POST",f"/api/customers/{cid}/contacts",request)
        new_id=response.get("id")
        if response.get("_http_status")!=200 or not re.fullmatch(r"CON-\d+",str(new_id or "")):
            problems.append(person_key+":联系人API未返回有效编号 "+j(response)[:250])
            update_contact_receipt(db,person_key,None,"failed",response,
                                   "联系人API未返回有效编号")
            continue
        contact_ids.append(new_id)
        # Read back the exact new row, never PATCH a technical DNC.
        # Unverified email is pending verification, not an opt-out.
        verified=prod.execute(
            "SELECT is_do_not_send,verify_result FROM contacts WHERE id=? AND customer_id=?",
            (new_id,cid)).fetchone()
        if not verified or verified["is_do_not_send"]!=0 or verified["verify_result"]!="待核验":
            problems.append(person_key+":CRM待核验状态未能确认")
            update_contact_receipt(db,person_key,new_id,"needs_review",response,
                                   "CRM待核验状态回读不一致；禁止自动改写真实禁联")
            continue
        update_contact_receipt(db,person_key,new_id,"succeeded",response,None)

    contact_ids=list(dict.fromkeys(contact_ids))
    complete=not problems
    status="succeeded" if complete else "partial"
    reason=("已同步企业及全部可写联系人" if complete else
            "企业已同步，但有联系人待复核："+ " | ".join(problems)[:1300])
    state(db,item,status,counted=1,cid=cid,contacts=contact_ids,reason=reason)
    for eid in item.get("source_entity_keys",[]):
        db.execute(
            """UPDATE vision_entities SET crm_request_raw_json=? WHERE entity_key=?""",
            (j(lead_payload(item)) if not details["existing"] else j({
                 "operation":"append_historic_profile","marker":marker}),eid))
    db.commit()
    update_entity_receipts(db,item,cid,company_response,status)
    return {"company":item["company_name"],"customer_id":cid,"status":status,
            "contacts_synced_or_existing":len(contact_ids),
            "contacts_need_review":len(problems)}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--execute",action="store_true",
                        help="Use real CRM HTTP write APIs; default only previews")
    parser.add_argument("--retry-partials",action="store_true",
                        help="Retry already-counted incomplete customer contacts, without a new company slot")
    parser.add_argument("--day",default=None,
                        help="Read-only display override; production always uses actual Beijing date")
    args=parser.parse_args()
    L.REPORT.mkdir(parents=True,exist_ok=True)
    with LOCK.open("a+") as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        db=connect()
        prod=read_production()
        items=plan_items()
        risky=duplicate_risk(items)
        day=today()
        previous=daily_count(db,day)
        if args.execute and args.day and args.day!=day:
            raise RuntimeError("生产执行不允许人为修改业务日期")
        if args.execute:
            check_server()
        crm=CRM(db)
        if not args.execute:
            todo=[x for x in items if not db.execute(
                "SELECT 1 FROM daily_company_import WHERE batch_key=? AND status='succeeded'",
                (x["batch_key"],)).fetchone()]
            print(j({"mode":"PREVIEW_ONLY","business_date":day,
                     "daily_hard_limit":DAILY_CAP,
                     "counted_today":previous,
                     "source_companies_in_plan":len(items),
                     "next_candidates":[{"name":x["company_name"],
                         "source_images":x["source_images"],
                         "contacts":len(x["contact_candidates"])}
                         for x in todo[:15]]}))
            prod.close();db.close()
            return
        remaining=max(0,DAILY_CAP-previous)
        run_id="exhibition-"+dt.datetime.now(DAY_TZ).strftime("%Y%m%dT%H%M%S%f")
        db.execute(
            "INSERT INTO daily_import_runs(run_id,day_beijing,began_at,requested_cap,"
            "companies_counted_before) VALUES(?,?,?,?,?)",
            (run_id,day,stamp(),DAILY_CAP,previous))
        db.commit()
        out=[]
        # Previous partial imports already consumed their original business
        # day's company quota; later remediation never creates a new company
        # or consumes another slot. Explicit --retry-partials allows an
        # authorized same-day repair without a second new-company batch.
        for item in items:
            old=db.execute("SELECT * FROM daily_company_import WHERE batch_key=?",
                           (item["batch_key"],)).fetchone()
            if not old or old["status"]!="partial" or not old["customer_id"]:
                continue
            if not args.retry_partials and old["last_day_beijing"]==day:
                continue
            current=company_owner(old["customer_id"],prod)
            if not current or current["owner_user_id"]!="usr_alex":
                out.append({"company":item["company_name"],"status":"partial",
                            "reason":"已有部分导入客户归属无法确认，不跨员工修改"})
                continue
            try:
                result=do_one(db,crm,prod,item,{
                    "customer_id":old["customer_id"],"existing":True})
                result["retry_existing_company"]=True
                out.append(result)
            except Exception as exc:
                state(db,item,"partial",reason="补全联系人失败："+str(exc)[:900])
                out.append({"company":item["company_name"],"status":"partial",
                            "reason":"补全联系人失败："+str(exc)[:300]})
        for item in items:
            if remaining<=0:break
            row=db.execute("SELECT * FROM daily_company_import WHERE batch_key=?",
                           (item["batch_key"],)).fetchone()
            if row and row["status"]=="succeeded":
                continue
            if row and row["counted_for_day"]:
                # Even partial customer imports count as having already
                # entered the CRM; do not spend a second day's company slot.
                continue
            details,reason=prepare_one(db,crm,prod,item,risky)
            if reason:
                mark_pending(db,item,reason)
                out.append({"company":item["company_name"],"status":"skipped",
                            "reason":reason[:250]})
                continue
            try:
                result=do_one(db,crm,prod,item,details)
                out.append(result)
            except Exception as exc:
                failure=f"{type(exc).__name__}: {str(exc)}"[:1100]
                prev=db.execute("SELECT * FROM daily_company_import WHERE batch_key=?",
                                (item["batch_key"],)).fetchone()
                state(db,item,"partial" if prev and prev["customer_id"] else "failed",
                      reason=failure)
                out.append({"company":item["company_name"],
                            "status":"failed","reason":failure})
                # Unknown/ambiguous network completion must not drive more
                # production writes until reconciliation, avoiding >10/day.
                if "CRM request failed" in failure or "归属不符" in failure:
                    break
            remaining=max(0,DAILY_CAP-daily_count(db,day))
        after=daily_count(db,day)
        db.execute(
            "UPDATE daily_import_runs SET finished_at=?,companies_counted_after=?,"
            "outcomes_json=? WHERE run_id=?",
            (stamp(),after,j(out),run_id))
        db.commit()
        # Do not claim success without customer IDs recorded in local journal.
        summary={
          "business_date":day,"daily_hard_limit":DAILY_CAP,
          "counted_before":previous,"counted_after":after,
          "newly_counted":after-previous,
          "completed_or_partial":[x for x in out if x.get("customer_id")],
          "skipped":[x for x in out if x.get("status")=="skipped"],
          "failed":[x for x in out if x.get("status")=="failed"],
          "run_id":run_id,
          "authoritative_audit_db":str(L.DB),
        }
        (L.REPORT/"daily_latest_result.json").write_text(
            json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps(summary,ensure_ascii=False))
        prod.close();db.close()
        # Export accurate visible CSVs from the authoritative local journal
        # after real CRM results have committed; no production SQL mutations.
        try:
            import exhibition_card_import_plan as PLAN_EXPORT
            import exhibition_card_master_table as MASTER_EXPORT
            import exhibition_card_validate as INTEGRITY
            PLAN_EXPORT.main()
            MASTER_EXPORT.main()
            INTEGRITY.main()
            # Independently reconcile the live IDs, all original source
            # evidence and historical DNC audit after each actual import.
            # This is read-only; it cannot clear DNC or send anything.
            import subprocess
            audit_script=Path(__file__).with_name("exhibition_card_crm_audit.py")
            interpreter=Path(__file__).resolve().parents[1]/".venv/bin/python"
            subprocess.run([str(interpreter),str(audit_script),"--report"],check=True,timeout=60)
        except Exception as exc:
            warning=f"CRM写入结果已保存在台账，但CSV汇总导出失败：{exc}"
            (L.REPORT/"daily_export_warning.txt").write_text(
                warning,encoding="utf-8")
            print(j({"warning":warning}),file=sys.stderr)


if __name__=="__main__":
    main()
