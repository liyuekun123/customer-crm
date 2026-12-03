"""Scoped, auditable Lanjing intake; never researches or sends to customers."""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import re
import secrets
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

import multi_sales_identity as SALES
import multi_sales_private_channels as PRIVATE_CHANNELS
import sales_auth_context as AUTH
import company_runtime_scope as SCOPE
import services as SV
from db import IdGen, get_conn, now_str
from importers import common as C

router = APIRouter(tags=["lanjing-intake"])
HOLD = "新接入客户待核验，禁止自动发信；人工确认准入后方可解除"


def ensure_schema(conn):
    from database_access import db_dialect
    if db_dialect(conn) == "postgresql":
        return
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS crm_integration_tokens(
      id TEXT PRIMARY KEY,owner_user_id TEXT NOT NULL REFERENCES crm_users(id),
      label TEXT NOT NULL,token_hash TEXT NOT NULL UNIQUE,
      permission TEXT NOT NULL CHECK(permission IN ('submit','direct')),
      daily_limit INTEGER NOT NULL DEFAULT 0,usage_day TEXT,
      usage_count INTEGER NOT NULL DEFAULT 0,total_calls INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,expires_at TEXT NOT NULL,last_used_at TEXT,revoked_at TEXT);
    CREATE INDEX IF NOT EXISTS idx_integration_token_owner
      ON crm_integration_tokens(owner_user_id,revoked_at);
    CREATE TABLE IF NOT EXISTS crm_customer_intake(
      id TEXT PRIMARY KEY,owner_user_id TEXT NOT NULL REFERENCES crm_users(id),
      token_id TEXT REFERENCES crm_integration_tokens(id),source TEXT NOT NULL,
      request_key TEXT NOT NULL,name TEXT,domain TEXT,country TEXT,notes TEXT,
      products_json TEXT NOT NULL DEFAULT '[]',evidence_json TEXT NOT NULL DEFAULT '[]',
      status TEXT NOT NULL,customer_id TEXT REFERENCES customers(id),
      rejection_reason TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
      UNIQUE(owner_user_id,source,request_key));
    CREATE INDEX IF NOT EXISTS idx_customer_intake_owner
      ON crm_customer_intake(owner_user_id,status,created_at);
    CREATE TABLE IF NOT EXISTS crm_intake_research_jobs(
      id TEXT PRIMARY KEY,
      intake_id TEXT NOT NULL UNIQUE REFERENCES crm_customer_intake(id),
      customer_id TEXT NOT NULL UNIQUE REFERENCES customers(id),
      status TEXT NOT NULL DEFAULT 'pending',
      attempts INTEGER NOT NULL DEFAULT 0,
      due_at TEXT NOT NULL,
      last_error TEXT,
      result_json TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_crm_intake_research_due
      ON crm_intake_research_jobs(status,due_at);
    CREATE TABLE IF NOT EXISTS crm_intake_trial_jobs(
      customer_id TEXT PRIMARY KEY REFERENCES customers(id),
      stage TEXT NOT NULL DEFAULT 'pending',
      attempts INTEGER NOT NULL DEFAULT 0,
      next_attempt_at TEXT NOT NULL,
      last_error TEXT,
      contact_id TEXT,
      outbox_id TEXT,
      updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_crm_intake_trial_due
      ON crm_intake_trial_jobs(stage,next_attempt_at);
    """)
    # Existing Lanjing production DBs predate structured pre-research fields.
    # Add nullable hints only; these are NOT verified contacts.
    cols={str(row[1]) for row in conn.execute("PRAGMA table_info(crm_customer_intake)")}
    for name in ("official_contact_email","official_contact_url"):
        if name not in cols:
            conn.execute("ALTER TABLE crm_customer_intake ADD COLUMN "+name+" TEXT")


def canonical_domain(website):
    raw = str(website or "").strip()
    if not raw:
        return None
    if len(raw)>512 or any(c in raw for c in ("\r","\n","\\","@")):
        raise HTTPException(422,"官网地址格式错误")
    url = urlsplit(raw if "://" in raw else "https://"+raw)
    if url.scheme not in ("http","https") or not url.hostname or url.username or url.password:
        raise HTTPException(422,"必须填写可识别的 HTTP(S) 官网")
    try:
        port=url.port
    except ValueError:
        raise HTTPException(422,"官网端口错误")
    if port not in (None,80,443):
        raise HTTPException(422,"不接受非标准端口")
    host=url.hostname.lower().removeprefix("www.").rstrip(".")
    if len(host)>253 or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+",host):
        raise HTTPException(422,"官网域名错误")
    try:
        ipaddress.ip_address(host)
        raise HTTPException(422,"不接受 IP 地址")
    except ValueError:
        pass
    if host.endswith((".local",".internal",".localhost",".lan")):
        raise HTTPException(422,"不接受内网域名")
    return host


class IntakeContactHint(BaseModel):
    """Third-party/first-party CONTACT HINT, not a verified CRM recipient."""
    name: str | None = Field(default=None,max_length=120)
    role: str | None = Field(default=None,max_length=140)
    email: str | None = Field(default=None,max_length=254)
    phone: str | None = Field(default=None,max_length=80)
    wechat: str | None = Field(default=None,max_length=80)
    level: str = Field(default="P3",pattern=r"^(P0|P1|P2|P3)$")
    source_type: str = Field(default="unverified",pattern=r"^(official|third_party|unverified)$")
    source_url: str | None = Field(default=None,max_length=1024)
    notes: str | None = Field(default=None,max_length=400)


class IntakeResearch(BaseModel):
    """Optional factual prescreen supplied by the submitter; all unverified."""
    business_type: str | None = Field(default=None,max_length=160)
    industry: str | None = Field(default=None,max_length=160)
    city: str | None = Field(default=None,max_length=120)
    address: str | None = Field(default=None,max_length=400)
    company_products: list[str] = Field(default_factory=list,max_length=20)
    applications: list[str] = Field(default_factory=list,max_length=20)
    size_summary: str | None = Field(default=None,max_length=800)
    production_capacity: str | None = Field(default=None,max_length=800)
    product_fit: str | None = Field(default=None,max_length=1000)
    potential_needs: str | None = Field(default=None,max_length=1000)
    import_evidence: str | None = Field(default=None,max_length=1200)
    outreach_strategy: str | None = Field(default=None,max_length=800)
    priority_hint: str | None = Field(default=None,max_length=80)
    researched_on: str | None = Field(default=None,pattern=r"^\d{4}-\d{2}-\d{2}$")
    research_report: str | None = Field(default=None,max_length=12000)
    contact_hints: list[IntakeContactHint] = Field(default_factory=list,max_length=12)


class Lead(BaseModel):
    company_name: str | None = None
    website: str | None = None
    country: str | None = None
    notes: str | None = None
    products: list[str] = Field(default_factory=list)
    evidence_urls: list[str] = Field(default_factory=list)
    official_contact_email: str | None = None
    official_contact_url: str | None = None
    initial_research: IntakeResearch | None = None
    idempotency_key: str | None = None


class ExternalResearchAppend(BaseModel):
    """An unverified incremental research revision for an EXISTING customer."""
    idempotency_key: str = Field(min_length=8,max_length=120)
    notes: str | None = Field(default=None,max_length=12000)
    products: list[str] = Field(default_factory=list,max_length=30)
    evidence_urls: list[str] = Field(default_factory=list,max_length=15)
    initial_research: IntakeResearch | None = None


class ExternalContactAppend(BaseModel):
    """A sourced person/contact claim, never a verified sending recipient."""
    idempotency_key: str = Field(min_length=8,max_length=120)
    name: str | None = Field(default=None,max_length=120)
    role: str | None = Field(default=None,max_length=160)
    email: str | None = Field(default=None,max_length=254)
    phone: str | None = Field(default=None,max_length=80)
    whatsapp: str | None = Field(default=None,max_length=80)
    wechat: str | None = Field(default=None,max_length=80)
    level: str = Field(default="P3",pattern=r"^(P0|P1|P2|P3)$")
    source_type: str = Field(default="unverified",pattern=r"^(official|third_party|unverified)$")
    source_url: str = Field(min_length=10,max_length=1024)
    notes: str | None = Field(default=None,max_length=1200)


def cleaned(lead):
    name=(lead.company_name or "").strip()
    domain=canonical_domain(lead.website)
    if not name and not domain:
        raise HTTPException(422,"公司名称或官网必填一项")
    if len(name)>200 or len(lead.country or "")>100 or len(lead.notes or "")>3000:
        raise HTTPException(422,"文本过长")
    if len(lead.products)>25 or len(lead.evidence_urls)>15:
        raise HTTPException(422,"产品或证据数量超限")
    if any(len(x)>140 for x in lead.products):
        raise HTTPException(422,"产品描述过长")
    research=lead.initial_research
    if research:
        for entries in (research.company_products,research.applications):
            if any(not isinstance(x,str) or len(x)>180 for x in entries):
                raise HTTPException(422,"初始调查产品或应用描述过长")
        for hint in research.contact_hints:
            if hint.email and not re.fullmatch(
                    r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",hint.email):
                raise HTTPException(422,"联系人线索邮箱格式不合法")
            if hint.source_url:
                url=urlsplit(hint.source_url)
                try:port=url.port
                except ValueError:raise HTTPException(422,"联系人来源链接端口不合法")
                if (url.scheme!="https" or not url.hostname or
                        url.username or url.password or port not in (None,443)):
                    raise HTTPException(422,"联系人来源须为标准公网 HTTPS 链接")
                canonical_domain(hint.source_url)
    evidence_urls=[]
    evidence_seen=set()
    for url in lead.evidence_urls:
        parsed=urlsplit(url)
        try:
            port=parsed.port
        except ValueError:
            raise HTTPException(422,"证据链接端口不合法")
        if (len(url)>1024 or parsed.scheme!="https" or not parsed.hostname
                or parsed.username or parsed.password or port not in (None,443)):
            raise HTTPException(422,"证据链接必须是标准 HTTPS 公网地址")
        canonical_domain(url)  # Store only public-looking links; never fetch here.
        normalized=parsed._replace(
            netloc=parsed.hostname.lower().rstrip("."),fragment=""
        ).geturl()
        if normalized not in evidence_seen:
            evidence_seen.add(normalized)
            evidence_urls.append(normalized)
    email=str(lead.official_contact_email or "").strip().lower()
    if email and (len(email)>254 or not re.fullmatch(
            r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",email)):
        raise HTTPException(422,"官方联系邮箱格式不合法")
    claimed_url=str(lead.official_contact_url or "").strip()
    if claimed_url:
        if not domain:
            raise HTTPException(422,"填写官方联系页面时必须提供对应企业官网")
        if len(claimed_url)>1024:
            raise HTTPException(422,"官方联系页面地址过长")
        parsed=urlsplit(claimed_url)
        if parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password:
            raise HTTPException(422,"官方联系页面必须是该企业官网的 HTTPS 页面")
        if canonical_domain(claimed_url)!=domain:
            raise HTTPException(422,"联系页面必须属于所填公司官网的同一域名")
        # Drop query/fragment: not suitable as persisted research evidence.
        claimed_url="https://"+domain+(parsed.path or "/")
    return dict(name=name or None,domain=domain,country=(lead.country or "").strip() or None,
                notes=(lead.notes or "").strip() or None,
                products_json=json.dumps(lead.products,ensure_ascii=False),
                evidence_json=json.dumps(evidence_urls,ensure_ascii=False),
                official_contact_email=email or None,
                official_contact_url=claimed_url or None,
                initial_research=research.model_dump(exclude_none=True) if research else None)


def initial_profile_md(values):
    """Preserve submitted prescreen in the existing customer profile field.

    Deliberately does not promote third-party research to verified customer
    status, verified CRM contacts, procurement demand, or send authorization.
    Worker official-site research appends its independently verified report.
    """
    if str(values.get("notes") or "").startswith(
            "【客户建档初始调查 · API 提交，尚待 CRM 核验】"):
        # A submit-only intake is stored as a readable prescreen in its
        # original notes. When later approved, preserve that exact report.
        return values["notes"]
    info=values.get("initial_research") or {}
    products=json.loads(values.get("products_json") or "[]")
    links=json.loads(values.get("evidence_json") or "[]")
    if not (info or values.get("notes") or products or links or
            values.get("official_contact_email") or values.get("official_contact_url")):
        return None
    lines=[
        "【客户建档初始调查 · API 提交，尚待 CRM 核验】",
        "资料状态：提交者提供的线索，不能认定采购意向、真实采购型号、联系人身份或进口事实；"
        "必须由 CRM Worker 独立核验后才能用于开发信准入。",
        "",
        "### 企业基础信息",
    ]
    for label,key in (("企业名称","name"),("官网域名","domain"),("国家","country")):
        if values.get(key):lines.append(f"- {label}：{values[key]}")
    for label,key in (
        ("企业类型","business_type"),("行业","industry"),("城市","city"),
        ("地址","address"),("企业规模","size_summary"),
        ("产能","production_capacity"),("录入优先级建议","priority_hint"),
        ("资料调查日期","researched_on"),
    ):
        if info.get(key):lines.append(f"- {label}（待核验）：{info[key]}")
    for label,items in (("企业公开主营产品",info.get("company_products") or []),
                        ("终端应用",info.get("applications") or []),
                        ("澜晶候选匹配产品",products)):
        if items:lines.append(f"- {label}（未证实采购）："+ "；".join(items))
    for label,key in (
        ("产品匹配依据","product_fit"),("潜在需求","potential_needs"),
        ("进口/海关证据判断","import_evidence"),
        ("建议联系策略","outreach_strategy"),
    ):
        if info.get(key):lines.append(f"- {label}（待核验）：{info[key]}")
    hints=info.get("contact_hints") or []
    if hints or values.get("official_contact_email") or values.get("official_contact_url"):
        lines.extend(["","### 联系渠道线索（未核验，非可发信联系人）"])
        if values.get("official_contact_email"):
            lines.append("- 声称官网公开邮箱（须核验官网/MX及岗位）："+
                         values["official_contact_email"])
        if values.get("official_contact_url"):
            lines.append("- 待访问的官方联系页："+values["official_contact_url"])
        for hint in hints:
            parts=[str(hint.get("level") or "P3"),"来源："+str(hint.get("source_type") or "unverified")]
            for label,key in (("姓名","name"),("岗位","role"),("邮箱","email"),
                              ("电话","phone"),("微信账号","wechat"),
                              ("来源网址","source_url"),("说明","notes")):
                if hint.get(key):parts.append(label+"："+str(hint[key]))
            lines.append("- 候选联系人："+ "；".join(parts)+"；未经核验")
    if links:
        lines.extend(["","### 资料来源（仅存链接，尚未由 CRM 验证内容）"])
        lines.extend("- "+url for url in links)
    if values.get("notes"):
        lines.extend(["","### 原始调查备注（保留原文）",values["notes"]])
    if info.get("research_report"):
        lines.extend(["","### 原始完整背调报告（提交者提供，未经 CRM 核验）",
                      info["research_report"]])
    return "\n".join(lines).strip()


def actor_for_web(request):
    uid=getattr(request.state,"crm_user_id",None)
    if uid:
        return uid
    if AUTH.enabled():
        raise HTTPException(401,"需要员工登录")
    return SALES.ALEX_ID


def key_for(values,provided):
    if provided is not None:
        if not 1<=len(provided.strip())<=120:
            raise HTTPException(422,"无效幂等键")
        return "key:"+provided.strip()
    identity=(values["domain"] or (
        C.norm_name(values["name"] or "")+"|"+
        (C.normalize_country(values.get("country")) or "").casefold()))
    return "company:"+hashlib.sha256(identity.encode()).hexdigest()


def customer_match(conn,values):
    """Guard direct CRM intake against legacy name-normalization drift.

    Older imported customers may have a compact norm_name (e.g. a joined brand)
    while newer intake uses token-separated names. A domainless Agent lead must
    never create a second company merely due to that formatting difference.
    When more than one plausible existing company exists, fail closed rather
    than silently assign one of its emails or research to an arbitrary record.
    """
    name=str(values.get("name") or "").strip()
    domain=str(values.get("domain") or "").strip().lower()
    country=C.normalize_country(values.get("country"))

    def compatible(row):
        other=C.normalize_country(row["country"])
        return not country or not other or country==other

    def resolved_id(row):
        return str(row["merged_into"] or row["id"])

    # A *verified exact* website domain remains the strongest single match.
    if domain:
        matches=conn.execute(
            """SELECT id,merged_into,country FROM customers
               WHERE lower(coalesce(domain,''))=?""",(domain,)).fetchall()
        ids=sorted({resolved_id(row) for row in matches if compatible(row)})
        if len(ids)==1:
            return ids[0]
        if len(ids)>1:
            raise HTTPException(409,detail={
                "code":"ambiguous_existing_customer",
                "message":"同一官网归属多个客户，请先处理重复客户，不再新建",
                "existing_customer_ids":ids})

    # Compare the *actual company name* as well as its normalized form;
    # require country compatibility and sufficiently distinctive identity.
    if name:
        norm=C.norm_name(name)
        compact=re.sub(r"[^a-z0-9\u4e00-\u9fff]","",norm)
        exact=re.sub(r"\s+"," ",name.casefold()).strip()
        matches=[]
        for row in conn.execute(
                """SELECT id,name,norm_name,country,domain,merged_into
                   FROM customers"""):
            if not compatible(row):
                continue
            other_exact=re.sub(r"\s+"," ",str(row["name"] or "").casefold()).strip()
            other_norm=C.norm_name(row["name"] or row["norm_name"])
            other_compact=re.sub(r"[^a-z0-9\u4e00-\u9fff]","",other_norm)
            strong=(exact and exact==other_exact) or (
                compact and len(compact)>=10 and compact==other_compact)
            if strong:
                matches.append(row)
        # Distinct supplied and established domains can denote two legal
        # entities with the same name; do not auto-merge them.
        ids=sorted({resolved_id(row) for row in matches})
        if len(ids)>1 or (ids and domain and any(
                row["domain"] and str(row["domain"]).lower()!=domain for row in matches)):
            raise HTTPException(409,detail={
                "code":"ambiguous_existing_customer",
                "message":"已有相同或高度相似公司名称，官网/归属需先人工核查",
                "existing_customer_ids":ids})
        if len(ids)==1:
            return ids[0]

    # Preserve historical alias and same-brand-cross-TLD matching, but never
    # silently match a customer from a known different country.
    found=C.find_customer(conn,name=name or None,domain=domain or None)
    if found:
        row=conn.execute(
            "SELECT id,country,merged_into FROM customers WHERE id=?",(found,)
        ).fetchone()
        if row and compatible(row):
            return resolved_id(row)
    return None


def create_held_customer(conn,values,owner):
    if not values["name"]:
        raise HTTPException(409,"官网还不能证明公司名称，请先填写确认的名称")
    existing=customer_match(conn,values)
    if existing:
        return existing,False
    cid=IdGen(conn,"customers","CUS").next()
    timestamp=now_str()
    profile=initial_profile_md(values)
    country=C.normalize_country(values["country"]) or values["country"]
    # New intake customers should not be blocked at draft scheduling merely
    # because the external Agent supplied a known country without an IANA
    # timezone. Unknown/multi-region countries still require a safe policy.
    inferred_zone=SV.tz_for(country)
    conn.execute("""INSERT INTO customers(
      id,name,norm_name,domain,country,tz,status,excluded,exclude_reason,
      source_primary,notes,profile_md,created_at,updated_at)
      VALUES(?,?,?,?,?,?,'待背调',1,?,'Customer Intake',?,?,?,?)""",
      (cid,values["name"],C.norm_name(values["name"]),values["domain"],
       country,inferred_zone,HOLD,
       values["notes"],profile,timestamp,timestamp))
    SALES.assign_new_customer(conn,cid,user_id=owner,
                              source="customer_intake",performed_by_user_id=owner)
    SV.log_change(conn,"customers",cid,"source_primary",None,"Customer Intake",
                  reason=HOLD,actor="customer_intake")
    return cid,True


def _decode_evidence_urls(raw):
    try:
        value=json.loads(raw or "[]") if isinstance(raw,str) else raw
    except (TypeError,ValueError):
        value=[]
    if not isinstance(value,list):
        return []
    out=[]
    seen=set()
    for item in value:
        url=str(item or "").strip()
        if not url:
            continue
        try:
            parsed=urlsplit(url)
            port=parsed.port
            if (parsed.scheme!="https" or not parsed.hostname
                    or parsed.username or parsed.password or port not in (None,443)):
                continue
            canonical_domain(url)
            normalized=parsed._replace(
                netloc=parsed.hostname.lower().rstrip("."),fragment=""
            ).geturl()
        except (ValueError,HTTPException):
            continue
        if normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out[:15]


def _merge_intake_evidence(conn,intake_id,incoming_json,*,actor):
    incoming=_decode_evidence_urls(incoming_json)
    if not incoming:
        return 0
    row=conn.execute(
        "SELECT evidence_json FROM crm_customer_intake WHERE id=?",
        (intake_id,),
    ).fetchone()
    if not row:
        return 0
    existing=_decode_evidence_urls(row["evidence_json"])
    seen=set(existing)
    added=[url for url in incoming if url not in seen]
    if not added:
        return 0
    merged=(existing+added)[:15]
    if merged==existing:
        return 0
    stamp=now_str()
    conn.execute(
        "UPDATE crm_customer_intake SET evidence_json=?,updated_at=? WHERE id=?",
        (json.dumps(merged,ensure_ascii=False),stamp,intake_id),
    )
    SV.log_change(
        conn,"crm_customer_intake",intake_id,"evidence_urls",
        f"{len(existing)} URLs",f"{len(merged)} URLs",
        reason="外部 Agent 补充来源页面；仅保存未核验 URL，需经第一方官网验证",
        actor=actor,
    )
    return len(merged)-len(existing)


def _merge_customer_hold_evidence(conn,customer_id,incoming_json,*,actor):
    if not customer_id or not _decode_evidence_urls(incoming_json):
        return 0
    customer=conn.execute(
        "SELECT source_primary,excluded,status,exclude_reason,merged_into FROM customers WHERE id=?",
        (customer_id,),
    ).fetchone()
    if (not customer or customer["source_primary"]!="Customer Intake"
            or int(customer["excluded"] or 0)!=1
            or customer["status"]!="待背调"
            or customer["exclude_reason"]!=HOLD
            or customer["merged_into"]):
        return 0
    intake=conn.execute(
        """SELECT i.id FROM crm_intake_research_jobs j
           JOIN crm_customer_intake i ON i.id=j.intake_id
           WHERE j.customer_id=? AND i.status='created_hold'
           ORDER BY i.created_at,i.id LIMIT 1""",
        (customer_id,),
    ).fetchone()
    if not intake:
        intake=conn.execute(
            """SELECT id FROM crm_customer_intake
               WHERE customer_id=? AND status='created_hold'
               ORDER BY created_at,id LIMIT 1""",
            (customer_id,),
        ).fetchone()
    return (_merge_intake_evidence(conn,intake["id"],incoming_json,actor=actor)
            if intake else 0)


def submit(conn,values,*,owner,source,token_id=None,idempotency=None,direct=False):
    key=(token_id+":" if token_id else "")+key_for(values,idempotency)
    old=conn.execute("""SELECT id,status,customer_id FROM crm_customer_intake
      WHERE owner_user_id=? AND source=? AND request_key=?""",
      (owner,source,key)).fetchone()
    if old:
        row_evidence_added=_merge_intake_evidence(
            conn,old["id"],values.get("evidence_json") or "[]",
            actor=f"{source}:{owner}",
        )
        canonical_evidence_added=0
        if source=="external_agent" and old["customer_id"]:
            canonical_evidence_added=_merge_customer_hold_evidence(
                conn,old["customer_id"],values.get("evidence_json") or "[]",
                actor=f"{source}:{owner}",
            )
        evidence_added=canonical_evidence_added or row_evidence_added
        return dict(ok=True,created=False,submission_id=old["id"],
                    status=old["status"],customer_id=old["customer_id"],
                    evidence_added=evidence_added)
    found=customer_match(conn,values)
    pending=conn.execute("""SELECT id FROM crm_customer_intake WHERE status='pending'
      AND ((domain IS NOT NULL AND domain=?) OR (name IS NOT NULL AND lower(name)=lower(?)))
      LIMIT 1""",(values["domain"],values["name"] or "")).fetchone()
    status="existing" if found else ("possible_duplicate" if pending else "pending")
    if direct and status=="pending" and values["name"]:
        found,created=create_held_customer(conn,values,owner)
        status="created_hold" if created else "existing"
    sid="INT-"+secrets.token_hex(10)
    now=now_str()
    # A submit-only Token has no customer profile yet. Preserve rich
    # initial_research in the EXISTING intake notes so that manual approval
    # can carry it forward without any schema migration or business writes.
    intake_notes=(initial_profile_md(values)
                  if values.get("initial_research") else values["notes"])
    conn.execute("""INSERT INTO crm_customer_intake(
      id,owner_user_id,token_id,source,request_key,name,domain,country,notes,
      products_json,evidence_json,status,customer_id,created_at,updated_at,
      official_contact_email,official_contact_url)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (sid,owner,token_id,source,key,values["name"],values["domain"],values["country"],
       intake_notes,values["products_json"],values["evidence_json"],status,found,now,now,
       values.get("official_contact_email"),values.get("official_contact_url")))
    evidence_added=0
    if source=="external_agent" and found:
        evidence_added=_merge_customer_hold_evidence(
            conn,found,values.get("evidence_json") or "[]",
            actor=f"{source}:{owner}",
        )
    return dict(ok=True,created=True,submission_id=sid,status=status,
                customer_id=found,evidence_added=evidence_added)


def verify_token(db_path,authorization):
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token=authorization[7:].strip()
    if not re.fullmatch(r"ljint_[A-Za-z0-9_-]{36,160}",token):
        return None
    digest=hashlib.sha256(token.encode()).hexdigest()
    try:
        with closing(SQLITE.read_only(db_path,timeout=5)) as conn:
            conn.row_factory=sqlite3.Row
            row=conn.execute("""SELECT t.id,t.owner_user_id,t.permission FROM crm_integration_tokens t
              JOIN crm_users u ON u.id=t.owner_user_id
              WHERE t.token_hash=? AND t.revoked_at IS NULL AND t.expires_at>?
              AND u.status='active'""",(digest,now_str())).fetchone()
            return dict(row) if row else None
    except (OSError,sqlite3.Error):
        return None


@router.post("/api/v1/integrations/customers")
async def external_submit(payload:Lead,request:Request):
    # Authorization independent of legacy single-user flag, so loopback cannot
    # bypass an external credential even before multi-user rollout.
    tid=request.headers.get("x-crm-integration-token-id","")
    if not re.fullmatch(r"tok_[0-9a-f]{20}",tid):
        raise HTTPException(401,"Agent Token 验证失败")
    try:
        user=AUTH.get_verified_user(request.method,AUTH.target_from_request(request),
             await request.body(),request.headers,str(SCOPE.selected_db()))
    except (AUTH.IdentityAssertionError,OSError,sqlite3.Error,ValueError):
        raise HTTPException(401,"未认证 Agent 身份")
    vals=cleaned(payload)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        tok=conn.execute("""SELECT owner_user_id,permission,daily_limit,usage_day,usage_count
          FROM crm_integration_tokens WHERE id=? AND revoked_at IS NULL AND expires_at>?""",
          (tid,now_str())).fetchone()
        if not tok or tok["owner_user_id"]!=user["id"]:
            raise HTTPException(401,"Token 不属于当前员工或已撤销")
        # No per-token or per-employee daily submission cap. Keep counters
        # solely for audit/observability; legacy daily_limit values are ignored.
        day=dt.datetime.now().strftime("%Y-%m-%d")
        used=tok["usage_count"] if tok["usage_day"]==day else 0
        conn.execute("""UPDATE crm_integration_tokens SET usage_day=?,usage_count=?,
          total_calls=total_calls+1,last_used_at=? WHERE id=?""",
          (day,used+1,now_str(),tid))
        result=submit(conn,vals,owner=user["id"],source="external_agent",token_id=tid,
                      idempotency=payload.idempotency_key,direct=tok["permission"]=="direct")
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/api/v1/integrations/customers/{customer_id}/research")
async def external_append_research(
        customer_id:str,payload:ExternalResearchAppend,request:Request):
    import customer_intake_enrichment_service as ENRICH
    return await ENRICH.append_research(customer_id,payload,request)


@router.post("/api/v1/integrations/customers/{customer_id}/contacts")
async def external_append_contact(
        customer_id:str,payload:ExternalContactAppend,request:Request):
    import customer_intake_enrichment_service as ENRICH
    return await ENRICH.append_contact(customer_id,payload,request)


@router.get("/api/intake/preview")
def preview(request:Request,website:str="",name:str=""):
    actor_for_web(request)
    vals=cleaned(Lead(website=website,company_name=name))
    conn=get_conn()
    try:
        return dict(domain=vals["domain"],name=vals["name"],
                    existing_customer_id=customer_match(conn,vals),
                    website_fetched=False,name_verified=False)
    finally:
        conn.close()


@router.post("/api/intake/quick")
def quick(payload:Lead,request:Request):
    # M6-22: employee writes are a separate rollout from signed multi-user
    # LOGIN. The original Alex single-user intake flow stays unchanged.
    import os
    if AUTH.enabled() and (os.environ.get("CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED")!="1"
             or os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED")!="1"
             or SCOPE.active_company()!="LANJING"):
        raise HTTPException(423,"Employee customer creation not activated")
    owner=actor_for_web(request)
    vals=cleaned(payload)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        result=submit(conn,vals,owner=owner,source="manual_quick",
                      idempotency=payload.idempotency_key,direct=bool(vals["name"]))
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


class TokenInput(BaseModel):
    label:str
    # Direct customer creation is the normal employee workflow; submit remains
    # available only when a caller explicitly wants a manual intake review.
    permission:str="direct"
    # 0 means unlimited submissions. usage_count remains an audit counter.
    daily_limit:int=0
    valid_days:int=90


@router.post("/api/intake/tokens")
def issue_token(payload:TokenInput,request:Request):
    owner=actor_for_web(request)
    if not payload.label.strip() or len(payload.label)>80 or payload.permission not in ("submit","direct"):
        raise HTTPException(422,"Token 名称或权限不合法")
    if not 1<=payload.valid_days<=365:
        raise HTTPException(422,"Token 有效期不合法")
    if AUTH.enabled() and getattr(request.state,"crm_user_role",None) not in ("sales","admin"):
        raise HTTPException(403,"当前员工角色无权签发 Agent Token")
    raw="ljint_"+secrets.token_urlsafe(36)
    tid="tok_"+secrets.token_hex(10)
    expiry=(dt.datetime.now()+dt.timedelta(days=payload.valid_days)).strftime("%Y-%m-%d %H:%M:%S")
    conn=get_conn()
    try:
        conn.execute("""INSERT INTO crm_integration_tokens(
          id,owner_user_id,label,token_hash,permission,daily_limit,created_at,expires_at)
          VALUES(?,?,?,?,?,?,?,?)""",
          (tid,owner,payload.label.strip(),hashlib.sha256(raw.encode()).hexdigest(),
           payload.permission,0,now_str(),expiry))
        conn.commit()
        return dict(id=tid,token=raw,permission=payload.permission,expires_at=expiry)
    finally:
        conn.close()


@router.post("/api/intake/tokens/{token_id}/revoke")
def revoke_token(token_id:str,request:Request):
    owner=actor_for_web(request)
    conn=get_conn()
    try:
        updated=conn.execute("""UPDATE crm_integration_tokens SET revoked_at=?
          WHERE id=? AND owner_user_id=? AND revoked_at IS NULL""",
          (now_str(),token_id,owner)).rowcount
        conn.commit()
        if not updated:
            raise HTTPException(404,"Token 不存在或已失效")
        return {"ok":True}
    finally:
        conn.close()


@router.get("/api/intake/overview")
def overview(request:Request):
    owner=actor_for_web(request)
    conn=get_conn()
    try:
        return overview_for_owner(conn,owner)
    finally:
        conn.close()


def overview_for_owner(conn,owner):
    """Canonical read-only intake projection for both native employee and web.

    The caller authenticates the employee. Every row comes from this owner's
    intake submissions, and progress never grants a separate mailbox scope.
    """
    employee=conn.execute(
        "SELECT status,role FROM crm_users WHERE id=?",(owner,)).fetchone()
    can_manage_tokens=bool(
        employee and employee["status"]=="active" and
        employee["role"] in ("sales","admin"))
    tokens=[dict(r) for r in conn.execute("""SELECT id,label,permission,daily_limit,
      usage_day,usage_count,total_calls,created_at,expires_at,last_used_at,revoked_at
      FROM crm_integration_tokens WHERE owner_user_id=? AND id LIKE 'tok_%'
      ORDER BY created_at DESC""",(owner,))]
    leads=[dict(r) for r in conn.execute("""SELECT i.id,i.name,i.domain,i.country,
      i.source,i.status,i.customer_id,i.created_at,i.notes,i.rejection_reason,
      i.official_contact_email,i.official_contact_url,
      i.products_json,i.evidence_json,c.owner_user_id current_customer_owner_user_id,
      t.label AS agent_name,j.status AS research_status,j.attempts AS research_attempts,
      j.last_error AS research_error FROM crm_customer_intake i
      LEFT JOIN customers c ON c.id=i.customer_id
      LEFT JOIN crm_integration_tokens t ON t.id=i.token_id
      LEFT JOIN crm_intake_research_jobs j ON j.intake_id=i.id
      WHERE i.owner_user_id=? AND i.source<>'external_agent_enrichment'
      ORDER BY i.created_at DESC,i.id DESC LIMIT 100""",(owner,))]
    counts={r[0]:r[1] for r in conn.execute("""SELECT status,count(*) FROM crm_customer_intake
      WHERE owner_user_id=? AND source<>'external_agent_enrichment'
      GROUP BY status""",(owner,))}
    enrichment_counts={r[0]:r[1] for r in conn.execute(
      """SELECT status,count(*) FROM crm_customer_intake
         WHERE owner_user_id=? AND source='external_agent_enrichment'
         GROUP BY status""",(owner,))}
    own_outbox,outbox_args=PRIVATE_CHANNELS.email_row(
        conn,owner,"e","email_outbox")
    own_inbound,inbound_args=PRIVATE_CHANNELS.email_row(
        conn,owner,"m","email_inbound")
    # A former owner may still see their original intake submission, but a
    # customer transfer must not reveal a new owner's private mail metrics.
    by_agent={r["token_id"]:dict(r) for r in conn.execute("""
      SELECT i.token_id,COUNT(*) AS leads,
        SUM(CASE WHEN i.status='existing' THEN 1 ELSE 0 END) AS duplicates,
        SUM(CASE WHEN i.status='created_hold' THEN 1 ELSE 0 END) AS created,
        SUM(CASE WHEN i.status IN ('pending','possible_duplicate') THEN 1 ELSE 0 END) AS pending,
        SUM(CASE WHEN i.status='created_hold' AND EXISTS(
          SELECT 1 FROM email_outbox e JOIN customers c ON c.id=e.customer_id
          WHERE e.customer_id=i.customer_id AND c.owner_user_id=?
            AND """+own_outbox+""") THEN 1 ELSE 0 END) AS accounts_with_drafts,
        SUM(CASE WHEN i.status='created_hold' AND EXISTS(
          SELECT 1 FROM email_outbox e JOIN customers c ON c.id=e.customer_id
          WHERE e.customer_id=i.customer_id AND c.owner_user_id=?
            AND """+own_outbox+"""
            AND e.status IN ('sent','delivered','sent_archive_failed'))
          THEN 1 ELSE 0 END) AS accounts_with_sends,
        SUM(CASE WHEN i.status='created_hold' AND EXISTS(
          SELECT 1 FROM email_inbound m JOIN customers c ON c.id=m.customer_id
          WHERE m.customer_id=i.customer_id AND c.owner_user_id=?
            AND """+own_inbound+""")
          THEN 1 ELSE 0 END) AS accounts_with_replies
      FROM crm_customer_intake i
      WHERE i.owner_user_id=? AND i.token_id IS NOT NULL
        AND i.source<>'external_agent_enrichment' GROUP BY i.token_id""",
      (owner,*outbox_args,owner,*outbox_args,owner,*inbound_args,owner))}
    for token in tokens:
        token["funnel"]=by_agent.get(token["id"],{})
    from lanjing_intake_progress_service import project as progress_project
    for lead in leads:
        lead["progress"] = (progress_project(conn,lead["customer_id"])
                            if lead["customer_id"] and lead["status"]=="created_hold"
                            and lead["current_customer_owner_user_id"]==owner
                            else None)
    funnel={row["stage"]:row["n"] for row in conn.execute("""
      SELECT COALESCE(t.stage,'not_started') stage,COUNT(*) n
      FROM crm_customer_intake i
      JOIN customers c ON c.id=i.customer_id AND c.owner_user_id=?
      LEFT JOIN crm_intake_trial_jobs t ON t.customer_id=i.customer_id
      WHERE i.owner_user_id=? AND i.status='created_hold'
      GROUP BY COALESCE(t.stage,'not_started')""",(owner,owner))}
    research={row["status"]:row["n"] for row in conn.execute("""
      SELECT COALESCE(j.status,'not_queued') status,COUNT(*) n
      FROM crm_customer_intake i
      JOIN customers c ON c.id=i.customer_id AND c.owner_user_id=?
      LEFT JOIN crm_intake_research_jobs j ON j.intake_id=i.id
      WHERE i.owner_user_id=? AND i.status='created_hold'
      GROUP BY COALESCE(j.status,'not_queued')""",(owner,owner))}
    return dict(tokens=tokens,submissions=leads,counts=counts,
                enrichment_counts=enrichment_counts,
                research_counts=research,trial_counts=funnel,
                total=sum(counts.values()),can_issue_token=can_manage_tokens,
                can_issue_direct_token=can_manage_tokens,
                can_revoke_token=can_manage_tokens)


@router.get("/api/intake/customers/{customer_id}/progress")
def customer_progress(customer_id:str,request:Request):
    # Same read-only shared-customer visibility as main CRM detail; external
    # Bearer credentials cannot authenticate this route at the gateway.
    actor_for_web(request)
    from lanjing_intake_progress_service import project as progress_project
    conn=get_conn()
    try:
        result=progress_project(conn,customer_id)
        if result is None:
            return {"available":False,"customer_id":customer_id}
        return {"available":True,**result}
    finally:
        conn.close()


@router.post("/api/intake/customers/{customer_id}/card-application-evidence")
def owner_confirm_handwritten_card_application(
        customer_id:str,request:Request,payload:dict):
    # Alex's signed original CRM route and Iris's native scoped route share
    # the same owner-verification and one transaction implementation.
    import db
    from pathlib import Path as _Path
    import owner_card_application_evidence as CARD
    data=CARD.CardApplicationIn.model_validate(payload)
    return CARD.attest_and_prepare(
        _Path(db.DB_PATH),actor_for_web(request),customer_id,data)


@router.post("/api/intake/customers/{customer_id}/manual-first-touch-release")
def manual_first_touch_release(customer_id:str,request:Request):
    """Explicit owner action: only releases the exact new-intake technical
    hold after real safety checks. Never creates/approves/sends messages."""
    actor=actor_for_web(request)
    from lanjing_intake_progress_service import project as progress_project
    import lanjing_intake_trial_service as TRIAL
    import lanjing_initial_outreach_service as FIRST
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        customer=TRIAL._entry(conn,customer_id)
        if not customer:
            raise HTTPException(409,"仅允许处于新接入技术暂挂的客户")
        if customer.get("owner_user_id")!=actor:
            raise HTTPException(403,"只有归属销售人员可以核准首封准备")
        progress=progress_project(conn,customer_id)
        if not progress or not progress["trial_first_touch_research_checks_passed"]:
            raise HTTPException(409,"须核验公司官网、行业方向和官网邮箱 MX")
        # Resolve a previously user-approved local EML against its ACTUAL
        # named recipient, not another verified generic mailbox.
        active=[dict(x) for x in conn.execute(
            """SELECT * FROM email_outbox WHERE customer_id=?
               AND status IN ('draft','awaiting_approval','approved',
                              'scheduled','sending','awaiting_confirmation')""",
            (customer_id,)).fetchall()]
        approved_manual=None
        if active:
            if len(active)!=1:
                raise HTTPException(409,"已有多封活动邮件，不能直接放行")
            msg=active[0]
            if (msg["status"]!="approved" or msg["approval_status"]!="approved"
                or not msg.get("approved_at") or msg.get("approved_by_user_id")!=actor
                or any(msg.get(k) for k in
                       ("scheduled_at","sent_at","smtp_message_id",
                        "email_mcp_msgid","crm_event_id",
                        "transport_job_account_id","send_at_utc"))):
                raise HTTPException(409,"已有邮件进入其它状态，必须先核实原队列")
            import multi_sales_original_draft_m632 as PERSONAL
            import email_outbox_service as EOS
            import manual_owner_intake_exclusion as MANUAL_SOFT
            PERSONAL._mine(conn,actor,msg["id"])
            if (PERSONAL._has_personal_handoff(conn,msg["id"])
                or not EOS.approval_valid(msg)
                or not MANUAL_SOFT.permitted(conn,msg,customer)):
                raise HTTPException(409,"原邮件缺少有效本人批准及收件人授权")
            cr=conn.execute(
                """SELECT * FROM contacts WHERE id=? AND customer_id=?
                   AND lower(email)=lower(?)""",
                (msg["contact_id"],customer_id,msg["to_addr"])).fetchone()
            if not cr:
                raise HTTPException(409,"原邮件收件人没有绑定当前客户")
            contact=dict(cr)
            approved_manual=msg
        else:
            contact=TRIAL._candidate(conn,customer)
        if not contact:
            raise HTTPException(409,"缺少可靠官方公司收件邮箱")
        try:
            _,history=FIRST._facts(conn,customer_id,contact["email"],require_link=False)
            blockers=TRIAL._hard_errors(
                conn,customer,contact,history,
                ignore_active_email_id=(approved_manual or {}).get("id"))
        except Exception as exc:
            raise HTTPException(409,"历史禁联检查失败，无法放行") from exc
        if blockers:
            raise HTTPException(409,"仍存在禁联/邮箱限制："+ "、".join(
                str(x)[:70] for x in blockers[:5]))
        now=now_str()
        changed=conn.execute(
            """UPDATE customers SET status='待开发',excluded=0,
               exclude_reason=NULL,updated_at=? WHERE id=? AND excluded=1
               AND status='待背调' AND exclude_reason=? AND owner_user_id=?
               AND COALESCE(merged_into,'')=''
               AND COALESCE(stop_reason,'')='' AND COALESCE(stop_note,'')=''""",
            (now,customer_id,HOLD,actor)).rowcount
        if changed!=1:
            raise HTTPException(409,"客户归属或暂挂状态已变化，请刷新")
        SV.log_change(conn,"customers",customer_id,"excluded","1","0",
            actor=actor,reason="负责人解除明确的新客技术暂挂；收件人MX和禁联检查通过，未调用SMTP")
        SV.log_change(conn,"customers",customer_id,"status","待背调","待开发",
            actor=actor,reason="仅解除临时技术暂挂，不代表确认采购意向")
        if approved_manual:
            conn.execute(
                """INSERT INTO crm_intake_trial_jobs(
                    customer_id,stage,next_attempt_at,updated_at,last_error,
                    contact_id,outbox_id)
                    VALUES(?,'manual_approved_unqueued',?,?,'',?,?)
                    ON CONFLICT(customer_id) DO UPDATE SET
                    stage='manual_approved_unqueued',
                    next_attempt_at=excluded.next_attempt_at,
                    updated_at=excluded.updated_at,last_error='',
                    contact_id=excluded.contact_id,outbox_id=excluded.outbox_id""",
                (customer_id,now,now,contact["id"],approved_manual["id"]))
            previous=str(approved_manual.get("error") or "")
            if (approved_manual.get("needs_attention")
                and previous.startswith("客户 lifecycle=do_not_contact")
                and "不能仅修改 CRM 状态假装已取消" in previous):
                cleared=conn.execute(
                    """UPDATE email_outbox SET needs_attention=0,error=NULL,
                       updated_at=? WHERE id=? AND status='approved'
                       AND scheduled_at IS NULL AND sent_at IS NULL
                       AND smtp_message_id IS NULL AND error=?""",
                    (now,approved_manual["id"],previous)).rowcount
                if cleared:
                    import notification_service as NOTIFY
                    NOTIFY.resolve_notification(conn,
                        "terminal-outbound:email:"+approved_manual["id"])
                    SV.log_change(conn,"email_outbox",approved_manual["id"],
                        "false_terminal_intake_attention_cleared",previous,"",
                        reason="临时新客暂挂误判终态，已核实无远端发送任务；邮件批准状态原样保留",
                        actor=actor)
        else:
            conn.execute(
                """INSERT INTO crm_intake_trial_jobs(
                    customer_id,stage,next_attempt_at,updated_at,last_error)
                    VALUES(?,'manual_first_touch_authorized',?,?,'')
                    ON CONFLICT(customer_id) DO UPDATE SET
                    stage=excluded.stage,updated_at=excluded.updated_at,
                    last_error=''""",(customer_id,now,now))
        import customer_lifecycle_service as LIFECYCLE
        LIFECYCLE.reconcile_customer(conn,customer_id,actor=actor)
        conn.commit()
        return {"ok":True,"customer_id":customer_id,
                "status":("manual_approved_unqueued" if approved_manual
                          else "manual_first_touch_authorized"),
                "contact_id":contact["id"],"contact_email":contact["email"],
                "existing_approved_email_id":(
                    approved_manual["id"] if approved_manual else None),
                "draft_created":False,"approved":bool(approved_manual),
                "scheduled":False,"sent":False}
    finally:
        conn.close()


class ProviderReceiptRetryConfirmation(BaseModel):
    receipt_id: str = Field(min_length=20,max_length=20)
    accept_possible_duplicate_provider_charge: bool = False


@router.post("/api/intake/customers/{customer_id}/confirm-provider-retry")
def confirm_provider_retry(customer_id:str,payload:ProviderReceiptRetryConfirmation,
                           request:Request):
    """Owner-only, explicit re-billing risk approval for one abandoned receipt.

    This only archives an *old unconfirmed* result and requeues CRM's normal
    Worker. It never invokes AI, drafts a real email, approves or sends mail.
    """
    actor=actor_for_web(request)
    if not payload.accept_possible_duplicate_provider_charge:
        raise HTTPException(400,"需要明确确认旧 Provider 结果无法核实且新请求可能再次计费")
    import lanjing_intake_trial_service as TRIAL
    import lanjing_intake_progress_service as PROGRESS
    import provider_result_receipt as RECEIPTS
    import email_ai_provider as AIP
    import lanjing_initial_outreach_service as FIRST
    conn=get_conn()
    archived=None
    try:
        conn.execute("BEGIN IMMEDIATE")
        customer=TRIAL._entry(conn,customer_id,manually_authorized=True)
        if not customer or customer.get("owner_user_id")!=actor:
            raise HTTPException(403,"仅归属负责人可处理已准入客户的 Provider 回执")
        trial_row=conn.execute(
            "SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",
            (customer_id,)).fetchone()
        trial=dict(trial_row) if trial_row else {}
        if (trial.get("stage")!="needs_human" or
                not str(trial.get("last_error") or "").startswith(
                    "provider_receipt_unsettled:") or trial.get("outbox_id")):
            raise HTTPException(409,"客户已不处于该中断回执处理状态，请刷新")
        current=PROGRESS.provider_receipt_recovery(conn,customer_id,trial)
        if (not current.get("can_confirm") or
                current.get("receipt_id")!=payload.receipt_id):
            raise HTTPException(
                409,"回执状态已变化、仍有活动请求或已有可恢复输出，拒绝重复调用")
        contact=TRIAL._candidate(conn,customer)
        if not contact:
            raise HTTPException(409,"官方收件邮箱不再满足首封条件")
        try:
            _,history=FIRST._facts(conn,customer_id,contact["email"],
                                   require_link=False)
            blockers=TRIAL._hard_errors(conn,customer,contact,history)
        except Exception as exc:
            raise HTTPException(409,"历史禁联检查暂不可用") from exc
        if blockers:
            raise HTTPException(409,"真实禁联/邮件门禁仍未通过："+",".join(
                str(x)[:80] for x in blockers[:5]))
        src,archived_path=RECEIPTS.archive_for_confirmed_retry(
            AIP.RUNTIME_SETTINGS_PATH.parent/"provider_receipts",
            payload.receipt_id)
        archived=(src,archived_path)
        conn.execute(
            """UPDATE crm_intake_trial_jobs SET
               stage='manual_first_touch_authorized',
               next_attempt_at=?,last_error='',updated_at=?
               WHERE customer_id=? AND stage='needs_human'""",
            (now_str(),now_str(),customer_id))
        SV.log_change(conn,"crm_intake_trial_jobs",customer_id,"stage",
                      "needs_human","manual_first_touch_authorized",
                      reason=("负责人明确接受一次新的 Provider 请求可能产生重复费用；"
                              "已封存旧未知回执 "+payload.receipt_id+
                              "；仅交回 CRM Worker 自动生成待审核草稿，不批准或发送"),
                      actor=actor)
        conn.commit()
        return {"ok":True,"customer_id":customer_id,"requeued":True,
                "old_receipt_archived":True,
                "new_provider_call_now":False,"draft_created":False,
                "approved":False,"sent":False}
    except HTTPException:
        conn.rollback()
        if archived:
            src,dest=archived
            try:src.parent.mkdir(parents=True,exist_ok=True);dest.rename(src)
            except OSError:pass
        raise
    except (OSError,sqlite3.Error) as exc:
        conn.rollback()
        if archived:
            src,dest=archived
            try:dest.rename(src)
            except OSError:pass
        raise HTTPException(503,"回执封存或重排未完成，未发起 Provider 调用，请刷新后重试") from exc
    finally:
        conn.close()


class Decision(BaseModel):
    company_name:str|None=None
    reason:str|None=None


def decide(sid,payload,request,approve):
    import os
    if AUTH.enabled() and (os.environ.get("CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED")!="1"
             or os.environ.get("CRM_EMPLOYEE_WORKSPACE_ENABLED")!="1"
             or SCOPE.active_company()!="LANJING"):
        raise HTTPException(423,"Employee intake decisions not activated")
    owner=actor_for_web(request)
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("""SELECT * FROM crm_customer_intake WHERE id=? AND owner_user_id=?""",
                         (sid,owner)).fetchone()
        if not row:
            raise HTTPException(404,"线索不存在或不属于当前员工")
        if row["status"] not in ("pending","possible_duplicate"):
            raise HTTPException(409,"该线索已处理")
        vals=dict(row)
        if payload.company_name and payload.company_name.strip():
            if len(payload.company_name.strip())>200:
                raise HTTPException(422,"公司名过长")
            vals["name"]=payload.company_name.strip()
        if approve:
            cid,created=create_held_customer(conn,vals,owner)
            status="created_hold" if created else "existing"
        else:
            if not (payload.reason or "").strip():
                raise HTTPException(422,"请填写拒绝原因")
            cid,status=None,"rejected"
        conn.execute("""UPDATE crm_customer_intake SET status=?,name=?,customer_id=?,
          rejection_reason=?,updated_at=? WHERE id=?""",
          (status,vals["name"],cid,None if approve else payload.reason,now_str(),sid))
        conn.commit()
        return dict(ok=True,status=status,customer_id=cid)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@router.post("/api/intake/submissions/{sid}/approve")
def approve(sid:str,payload:Decision,request:Request):
    return decide(sid,payload,request,True)


@router.post("/api/intake/submissions/{sid}/reject")
def reject(sid:str,payload:Decision,request:Request):
    return decide(sid,payload,request,False)
