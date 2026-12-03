"""Append-only external AI enrichment for already owned Lanjing CRM customers.

Uses the existing intake audit journal and contacts table. Does not send, approve,
release exclusions, overwrite independently verified facts, or invoke research.
"""
from __future__ import annotations
from contact_identity_policy import mailbox_kind

import hashlib
import json
import re
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException

import customer_intake as INTAKE
import sales_auth_context as AUTH
import company_runtime_scope as SCOPE
import services as SV
from db import IdGen, now_str

SOURCE="external_agent_enrichment"
MAX_PROFILE_CHARS=240000


def _hash(payload):
    obj=payload.model_dump(mode="json",exclude_none=True,exclude={"idempotency_key"})
    raw=json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _url(value):
    url=str(value or "").strip()
    parsed=urlsplit(url)
    try: port=parsed.port
    except ValueError:raise HTTPException(422,"来源链接端口无效")
    if (len(url)>1024 or parsed.scheme!="https" or not parsed.hostname or
            parsed.username or parsed.password or port not in (None,443)):
        raise HTTPException(422,"来源链接必须是公共 HTTPS 地址")
    INTAKE.canonical_domain(url)  # Validation only; NEVER fetch arbitrary URLs.
    return parsed._replace(netloc=parsed.hostname.lower(),fragment="").geturl()


def _official_domain_relation(source_type,url,customer_domain):
    """An official source can be a brand/group/alternate domain.

    A different domain is a review signal, not grounds for rejecting an
    unverified contact candidate or silently labelling it third-party.
    """
    if source_type!="official":
        return "not_applicable"
    if not customer_domain:
        return "customer_domain_missing"
    source=INTAKE.canonical_domain(url)
    master=INTAKE.canonical_domain(customer_domain)
    if source==master or source.endswith("."+master):
        return "same_domain"
    return "cross_domain_needs_review"


async def _principal(request):
    tid=request.headers.get("x-crm-integration-token-id","")
    if not re.fullmatch(r"tok_[0-9a-f]{20}",tid):
        raise HTTPException(401,"无效 Agent Token")
    try:
        actor=AUTH.get_verified_user(
            request.method,AUTH.target_from_request(request),
            await request.body(),request.headers,str(SCOPE.selected_db()))
    except (AUTH.IdentityAssertionError,OSError,ValueError):
        raise HTTPException(401,"Agent 身份校验失败")
    return actor,tid


def _own_customer(conn,cid,actor,tid):
    if not re.fullmatch(r"CUS-[0-9]+",cid):
        raise HTTPException(404,"无效客户编号")
    tok=conn.execute(
        """SELECT owner_user_id,permission FROM crm_integration_tokens
           WHERE id=? AND revoked_at IS NULL AND expires_at>?""",
        (tid,now_str())).fetchone()
    if not tok or tok["owner_user_id"]!=actor["id"] or tok["permission"]!="direct":
        raise HTTPException(403,"仅员工本人 direct Token 可补充正式客户")
    customer=conn.execute(
        """SELECT * FROM customers WHERE id=? AND owner_user_id=?
           AND COALESCE(merged_into,'')=''""",(cid,actor["id"])).fetchone()
    if not customer:
        raise HTTPException(404,"客户不存在、不属于该员工或已并入其他客户")
    return dict(customer)


def _prior(conn,owner,kind,cid,key,digest):
    if not key or not 8<=len(key.strip())<=120:
        raise HTTPException(422,"幂等键需 8–120 字符")
    request_key=f"{kind}:{cid}:{key.strip()}"
    row=conn.execute(
        """SELECT id,status,notes FROM crm_customer_intake
           WHERE owner_user_id=? AND source=? AND request_key=?""",
        (owner,SOURCE,request_key)).fetchone()
    if row and not str(row["notes"] or "").startswith("payload_sha256:"+digest+"\n"):
        raise HTTPException(409,"相同幂等键对应不同内容，请新调查使用新键")
    return request_key,row


def _audit(conn,customer,actor,tid,key,digest,status,body,products,urls):
    sid="INT-"+secrets.token_hex(10)
    stamp=now_str()
    conn.execute(
        """INSERT INTO crm_customer_intake(
           id,owner_user_id,token_id,source,request_key,name,domain,country,
           notes,products_json,evidence_json,status,customer_id,created_at,updated_at)
           VALUES(?,?,?, 'external_agent_enrichment',?,?,?,?,?,?,?,?,?,?,?)""",
        (sid,actor,tid,key,customer["name"],customer["domain"],customer["country"],
         "payload_sha256:"+digest+"\n"+body,
         json.dumps(products,ensure_ascii=False),json.dumps(urls,ensure_ascii=False),
         status,customer["id"],stamp,stamp))
    return sid


async def append_research(cid,payload,request):
    actor,tid=await _principal(request)
    if not (payload.notes or payload.products or payload.evidence_urls or payload.initial_research):
        raise HTTPException(422,"至少填写一项调查内容")
    conn=INTAKE.get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        customer=_own_customer(conn,cid,actor,tid)
        values=INTAKE.cleaned(INTAKE.Lead(
            company_name=customer["name"],
            website=("https://"+customer["domain"] if customer["domain"] else None),
            country=customer["country"],notes=payload.notes,
            products=payload.products,evidence_urls=payload.evidence_urls,
            initial_research=payload.initial_research))
        digest=_hash(payload)
        key,old=_prior(conn,actor["id"],"research",cid,payload.idempotency_key,digest)
        if old:
            conn.commit()
            return {"ok":True,"created":False,"status":"already_appended",
                    "customer_id":cid,"submission_id":old["id"]}
        report=INTAKE.initial_profile_md(values)
        if not report:raise HTTPException(422,"没有有效补充资料")
        stamp=now_str()
        section=(
            "\n\n---\n\n### 外部 AI 追加背调 · "+stamp+
            "\n**资料状态：未独立核验，不是已确认采购意向。**\n\n"+report)
        old_profile=str(customer.get("profile_md") or "")
        if len(old_profile)+len(section)>MAX_PROFILE_CHARS:
            raise HTTPException(409,"该客户背调文档已满；请先人工归档旧证据")
        conn.execute(
            """UPDATE customers SET profile_md=?,updated_at=?
               WHERE id=? AND owner_user_id=?""",
            (old_profile+section,stamp,cid,actor["id"]))
        links=json.loads(values["evidence_json"])
        sid=_audit(conn,customer,actor["id"],tid,key,digest,
                   "research_appended",report,
                   json.loads(values["products_json"]),links)
        SV.log_change(
            conn,"customers",cid,"external_research_revision",
            None,sid,actor="external_agent:"+actor["id"],
            reason="外部 AI 只追加未经核验的背调，不修改销售状态、联系方式或发信权限",
            evidence={"submission_id":sid,"payload_sha256":digest,"source_urls":links})
        conn.commit()
        return {"ok":True,"created":True,"status":"research_appended",
                "customer_id":cid,"submission_id":sid,
                "profile_appended":True,"verified":False,"sent":False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


async def append_contact(cid,payload,request):
    actor,tid=await _principal(request)
    url=_url(payload.source_url)
    email=str(payload.email or "").strip().lower()
    if email and not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",email):
        raise HTTPException(422,"邮箱格式错误")
    if not (email or payload.phone or payload.whatsapp or payload.wechat
            or (payload.name and payload.role)):
        raise HTTPException(422,"至少提交联系方式或具名+岗位线索")
    conn=INTAKE.get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        customer=_own_customer(conn,cid,actor,tid)
        source_relation=_official_domain_relation(
            payload.source_type,url,customer.get("domain"))
        digest=_hash(payload)
        key,old=_prior(conn,actor["id"],"contact",cid,payload.idempotency_key,digest)
        if old:
            m=re.search(r"\ncontact_id:(CON-[0-9]+)",old["notes"] or "")
            conn.commit()
            return {"ok":True,"created":False,"status":"already_submitted",
                    "customer_id":cid,"submission_id":old["id"],
                    "contact_id":m.group(1) if m else None,
                    "source_domain_relation":source_relation}
        if email:
            elsewhere=conn.execute(
                """SELECT id FROM contacts WHERE lower(trim(email))=?
                   AND customer_id<>? LIMIT 1""",(email,cid)).fetchone()
            if elsewhere:
                raise HTTPException(409,"邮箱已归属其他客户，需先核实联系人身份")
            prior=conn.execute(
                """SELECT id FROM contacts WHERE customer_id=?
                   AND lower(trim(email))=? LIMIT 1""",(cid,email)).fetchone()
        elif payload.name and (payload.phone or payload.whatsapp or payload.wechat):
            prior=conn.execute(
                """SELECT id FROM contacts WHERE customer_id=?
                   AND lower(trim(COALESCE(name,'')))=lower(trim(?))
                   AND ((?<>'' AND trim(COALESCE(phone,''))=trim(?))
                     OR (?<>'' AND trim(COALESCE(whatsapp,''))=trim(?))
                     OR (?<>'' AND trim(COALESCE(wechat,''))=trim(?)))
                   LIMIT 1""",(cid,payload.name,
                               payload.phone or "",payload.phone or "",
                               payload.whatsapp or "",payload.whatsapp or "",
                               payload.wechat or "",payload.wechat or "")).fetchone()
        elif payload.name and payload.role:
            prior=conn.execute(
                """SELECT id FROM contacts WHERE customer_id=?
                   AND lower(trim(COALESCE(name,'')))=lower(trim(?))
                   AND lower(trim(COALESCE(role,'')))=lower(trim(?))
                   AND COALESCE(email,'')='' AND COALESCE(phone,'')=''
                   AND COALESCE(whatsapp,'')='' LIMIT 1""",
                (cid,payload.name,payload.role)).fetchone()
        else:
            prior=None
        contact_id=prior["id"] if prior else IdGen(conn,"contacts","CON").next()
        # A repeat sourced submission should enrich an existing named entry,
        # not generate a second contact because WeChat arrived later.
        if prior and payload.wechat:
            old_wechat=conn.execute(
                "SELECT wechat FROM contacts WHERE id=?",(contact_id,)
            ).fetchone()["wechat"]
            requested=payload.wechat.strip()
            if old_wechat and old_wechat.strip()!=requested:
                raise HTTPException(409,"联系人已有不同微信号，需先人工核实")
            if not old_wechat:
                conn.execute(
                    "UPDATE contacts SET wechat=? WHERE id=? AND (wechat IS NULL OR trim(wechat)='')",
                    (requested,contact_id))
                SV.log_change(
                    conn,"contacts",contact_id,"wechat",
                    None,requested,actor="external_agent:"+actor["id"],
                    reason="外部API按同名和电话匹配原联系人后补充微信账号；未核验账号可用性",
                    evidence={"source_url":url,"payload_sha256":digest})
        if not prior:
            stamp=now_str()
            source_review_note=""
            if source_relation=="cross_domain_needs_review":
                source_review_note=(
                    "；官网归属待核验：来源域名 "+
                    INTAKE.canonical_domain(url)+" 与客户主档 "+
                    str(customer["domain"])+" 不同，不能据此确认官方归属")
            elif source_relation=="customer_domain_missing":
                source_review_note="；官网归属待核验：客户主档尚无官网域名"
            note=("外部 AI 联系人候选 · 未独立核验；来源类型："+payload.source_type+
                  "；公开来源："+url+"；提交时间："+stamp+
                  "；推荐联系人优先级："+payload.level+
                  source_review_note+
                  ("；备注："+payload.notes if payload.notes else ""))
            conn.execute(
                """INSERT INTO contacts(
                   id,customer_id,name,role,level,email,email_type,
                   phone,whatsapp,wechat,is_primary,is_fallback,is_do_not_send,
                   source,verified_at,email_mx,verify_result,verify_note,notes)
                   VALUES(?,?,?,?,?,?,?,?,?,?,0,0,0,?,NULL,NULL,'待核验',?,?)""",
                (contact_id,cid,payload.name,payload.role,payload.level,email or None,
                 mailbox_kind(email,payload.name),payload.phone,payload.whatsapp,
                 payload.wechat.strip() if payload.wechat else None,
                 "External Agent API:"+payload.source_type,
                 "external_agent_unverified_needs_research",note))
            SV.log_change(
                conn,"contacts",contact_id,"created",None,"待核验",
                actor="external_agent:"+actor["id"],
                reason="外部 API 新增联系候选；禁止发信，需独立核对官网、MX和历史禁联",
                evidence={"source_url":url,"source_type":payload.source_type,
                          "source_domain_relation":source_relation,
                          "payload_sha256":digest})
        body="contact_id:"+contact_id+"\n"+json.dumps(
            payload.model_dump(mode="json",exclude_none=True),
            ensure_ascii=False,sort_keys=True)
        sid=_audit(conn,customer,actor["id"],tid,key,digest,
                   "contact_existing" if prior else "contact_added",body,[],[url])
        conn.commit()
        return {"ok":True,"created":not bool(prior),
                "status":"contact_existing" if prior else "contact_added",
                "customer_id":cid,"contact_id":contact_id,"submission_id":sid,
                "source_domain_relation":source_relation,
                "verified":False if not prior else None,
                "is_do_not_send":False if not prior else None,"sent":False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
