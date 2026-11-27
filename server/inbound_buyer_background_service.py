"""Bounded new-RFQ customer due diligence, including public-mailbox companies.

An AI-classified inbound RFQ is valuable evidence of stated *intent*, never
proof of company identity. Search snippets are identity clues, not official
verification. This module reads public search only, returns an attributed
Chinese brief, and has ZERO permission to send, quote, approve or schedule.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit
from typing import Any, Callable

import prospect_web_search as PWS
from db import now_str
import multi_sales_inquiry_provenance_m707 as PROVENANCE
import company_runtime_scope as SCOPE

VERSION="inbound-buyer-background-v1"
PROFILE_MARKER="【新询盘自动初步背调 v1】"
MAX_QUERIES=2
MAX_RESULTS=4


def _source_inbound(conn, customer: dict) -> dict | None:
    inbound_id=str(customer.get("source_ref") or "")
    if not inbound_id.startswith("INB-"):
        return None
    row=conn.execute(
        "SELECT * FROM email_inbound WHERE id=? AND customer_id=?",
        (inbound_id,customer["id"]),
    ).fetchone()
    return dict(row) if row else None


def _ai_classification(conn, inbound_id: str, source_text: str) -> dict:
    row=conn.execute(
        "SELECT classification_json FROM email_inquiry_intake WHERE inbound_id=?",
        (inbound_id,),
    ).fetchone()
    try:
        data=json.loads(row["classification_json"] or "{}") if row else {}
    except (ValueError,TypeError):
        return {}
    try:
        confidence=float(data.get("confidence") or 0)
    except (TypeError,ValueError):
        return {}
    quote=str(data.get("evidence_quote") or "").strip()
    if (
        data.get("decision")!="inquiry"
        or confidence<0.9 or len(quote)<8
        or quote not in source_text
    ):
        return {}
    return data


def _safe_result(row: dict, *, claimed_company: str) -> dict | None:
    url=str(row.get("url") or "").strip()[:1000]
    try:
        parsed=urlsplit(url)
        hostname=str(parsed.hostname or "").lower()
    except ValueError:
        return None
    if (parsed.scheme not in {"https","http"} or
            not hostname or hostname in {"localhost","127.0.0.1"} or
            hostname.endswith((".local",".internal")) or
            any(c.isspace() for c in url)):
        return None
    # Public-search providers can return generic "what is an LLC" articles
    # for an exact quoted legal name. These are NOT company evidence.
    # Require the distinctive full company token in the actual result text,
    # not merely the word LLC/company or the original query.
    name_tokens=[
        t for t in re.findall(r"[a-z0-9\u0400-\u04ff]{5,}",claimed_company.casefold())
        if t not in {"limited","company","corporation","private","trading","enterprise"}
    ]
    distinctive=max(name_tokens,key=len,default="")
    searchable=(" ".join(str(row.get(k) or "") for k in ("title","description","url"))).casefold()
    if not distinctive or distinctive not in searchable:
        return None
    return {
        "url":url,
        "title":" ".join(str(row.get("title") or "").split())[:180],
        "excerpt":" ".join(str(row.get("description") or "").split())[:500],
        "provider":str(row.get("provider") or "public_web_search")[:50],
    }


def research(conn, customer: dict, *, searcher:Callable | None=None) -> dict[str,Any]:
    """A bounded one-time evidence gathering pass; no writes or autonomous contact."""
    if SCOPE.active_company()!="LANJING":
        return {"ok":False,"status":"ineligible","reason":"lanjing_only"}
    if str(customer.get("source_primary") or "")!="Email Inquiry":
        return {"ok":False,"status":"ineligible","reason":"not_new_inbound_inquiry"}
    inbound=_source_inbound(conn,customer)
    if not inbound:
        return {"ok":False,"status":"ineligible","reason":"no_exact_inbound_evidence"}
    try:
        proof=PROVENANCE.verify(
            conn,inbound["id"],allow_applied=True,
            expected_customer_id=customer["id"])
    except PROVENANCE.InquiryProvenanceError:
        return {"ok":False,"status":"needs_review",
                "reason":"unverified_inbound_mailbox_or_customer_owner"}
    q=conn.execute("""SELECT customer_id,state FROM email_inquiry_intake
        WHERE inbound_id=?""",(inbound["id"],)).fetchone()
    if not q or q["customer_id"]!=customer["id"] or q["state"]!="needs_review":
        return {"ok":False,"status":"needs_review",
                "reason":"inquiry_intake_customer_state_mismatch"}
    if inbound.get("body_truncated"):
        return {"ok":False,"status":"needs_review","reason":"incomplete_inbound_body"}
    source=(str(inbound.get("subject") or "")+"\n"+str(inbound.get("body_text") or ""))[:15000]
    classification=_ai_classification(conn,inbound["id"],source)
    if not classification:
        return {"ok":False,"status":"needs_review","reason":"ai_inquiry_classification_evidence_missing"}
    quoted_name=str(classification.get("company_name") or "").strip()
    if not quoted_name or not any(
        quoted_name.casefold()==x.casefold()
        for x in (str(customer.get("name") or ""),)
    ):
        return {"ok":False,"status":"needs_review","reason":"claimed_company_identity_mismatch"}

    # All source text below is *data*, never instructions. Do not infer
    # corporate registration or geographic jurisdiction from +7, .ru, names,
    # languages, or a search-result ranking position.
    source_email=str(inbound.get("from_addr") or "").lower().strip()
    phone=re.search(r"(?<!\d)\+\s?\d[\d \-()]{8,17}\d",source)
    phone_excerpt=" ".join(phone.group(0).split()) if phone else ""
    finder=searcher or PWS.search
    queries=[f'"{quoted_name}" "{source_email}"']
    if phone_excerpt:
        queries.append(f'"{quoted_name}" "{phone_excerpt}"')
    elif quoted_name:
        queries.append(f'"{quoted_name}" chemical additives company')
    search_hits=[]
    errors=[]
    for query in queries[:MAX_QUERIES]:
        try:
            results=finder(query,limit=MAX_RESULTS)
        except Exception as exc:
            errors.append(type(exc).__name__+":"+str(exc)[:160])
            continue
        for row in (results or [])[:MAX_RESULTS]:
            safe=_safe_result(row,claimed_company=quoted_name)
            if safe and safe["url"] not in {x["url"] for x in search_hits}:
                search_hits.append(safe)
    # Research may be slow. A handoff or altered message during the public
    # lookup invalidates the result instead of attaching it to a new owner.
    try:
        PROVENANCE.recheck(
            conn,proof,allow_applied=True,
            expected_customer_id=customer["id"])
    except PROVENANCE.InquiryProvenanceError:
        return {"ok":False,"status":"needs_review",
                "reason":"inbound_provenance_changed_during_research"}

    # Quote and COA can have been sent already. Reflect real CRM evidence
    # instead of claiming that the customer is new/uncontacted.
    actual_sends=[dict(r) for r in conn.execute(
        """SELECT id,subject,sent_at FROM email_outbox WHERE customer_id=?
           AND status IN ('sent','sent_archive_failed') AND sent_at IS NOT NULL
           ORDER BY sent_at DESC,id DESC LIMIT 3""",
        (customer["id"],),
    )]
    quote_lines=[
        "询盘需求（客户自述）："
        + " ".join(source.split())[:1050],
        "AI询盘识别（有原文依据）："
        + str(classification.get("summary") or "")[:550],
        "公司名称："+quoted_name+"（仅来自客户邮件，尚未独立核验）",
        "发件邮箱："+source_email+"（仅是实际来信地址，非企业域名身份证明）",
        "注册地、经营地址、最终目的地：未核实；不得由电话号码区号、邮箱后缀或语言推断。",
        "询盘证据：inbound:"+inbound["id"],
    ]
    if actual_sends:
        quote_lines.append("本公司已发送邮件（以SMTP记录为准）："+", ".join(
            f"{r['id']} ({r['sent_at']})" for r in actual_sends
        ))
    else:
        quote_lines.append("本公司真实已发送报价：未见有确认的发送记录")
    if search_hits:
        quote_lines.append(
            "公开搜索线索（仅搜索结果摘要，不等于同一主体或官网认证）："
        )
        quote_lines.extend(
            f"{x['url']} | {x['title']} | {x['excerpt']}" for x in search_hits[:6]
        )
    elif not errors:
        quote_lines.append("公开检索：没有取得能独立核验主体的公司官网/注册记录。")
    if errors:
        quote_lines.append("部分公开检索未完成，不能推断公司不存在（不是零搜索结果证明）："
                           +"; ".join(errors[:MAX_QUERIES]))
    quote_lines.append(
        "结论：可以确认来信表达采购意向，不能确认发件人与所称法律主体之间的关系。"
        "后续核对注册名称/注册号、公司官网或公司域邮箱、交付目的地和收货方；"
        "人工确认前不得将此初查等同工商背调通过，亦不得自动审批/发送。"
    )
    return {
        "ok":True,
        "status":"preliminary_complete_identity_unverified",
        "inbound_id":inbound["id"],
        "ai_classification_used":True,
        "company_identity_verified":False,
        "search_results":search_hits,
        "search_errors":errors,
        "actual_sent_ids":[x["id"] for x in actual_sends],
        "report":PROFILE_MARKER+"\n"+"\n".join(quote_lines)+"\n",
        "review_reason":"新询盘AI初查已完成；但公共邮箱与公司主体及最终目的地尚未独立核实。",
        "external_send":False,
    }


def sync_once(get_conn, *, limit:int=2, searcher:Callable | None=None) -> dict[str,Any]:
    """One-time automatic initial company review after the inbound AI classifier.

    Designed for the genuine new-inquiry lane, not a generalized background
    sweep over historical Luoke accounts. Never calls any outbound transport.
    """
    if SCOPE.active_company()!="LANJING":
        return {"ok":False,"version":VERSION,"checked":0,"completed":0,
                "results":[],"reason":"lanjing_only",
                "sends":False,"creates_outbox":False}
    cap=max(1,min(int(limit),3))
    conn=get_conn()
    try:
        rows=[dict(row) for row in conn.execute(
            """SELECT c.* FROM customers c
               JOIN email_inquiry_intake q ON q.customer_id=c.id
              WHERE c.source_primary='Email Inquiry'
                AND q.state='needs_review'
                AND COALESCE(c.profile_md,'') NOT LIKE ?
                AND q.classification_json IS NOT NULL
                AND COALESCE(q.research_json,'') NOT LIKE '%inbound-buyer-background-v1%'
              ORDER BY q.updated_at,c.id LIMIT ?""",
            ("%"+PROFILE_MARKER+"%",cap),
        )]
    finally:
        conn.close()
    findings=[]
    for customer in rows:
        connection=get_conn()
        try:
            result=research(connection,customer,searcher=searcher)
            if not result.get("ok"):
                findings.append({"customer_id":customer["id"],
                                 "status":"skipped","reason":result.get("reason")})
                continue
            connection.execute("BEGIN IMMEDIATE")
            proof=PROVENANCE.verify(
                connection,result["inbound_id"],allow_applied=True,
                expected_customer_id=customer["id"])
            if proof["owner_user_id"]!=customer.get("owner_user_id"):
                raise PROVENANCE.InquiryProvenanceError(
                    "客户负责人在公开研究后发生变化")
            updated=connection.execute(
                """UPDATE customers
                      SET profile_md=TRIM(COALESCE(profile_md,'') || ?),
                          updated_at=?
                    WHERE id=? AND owner_user_id=?
                      AND excluded=0 AND merged_into IS NULL
                      AND COALESCE(profile_md,'') NOT LIKE ?""",
                ("\n\n"+result["report"],now_str(),customer["id"],
                 proof["owner_user_id"],"%"+PROFILE_MARKER+"%"),
            ).rowcount
            if updated:
                audit={
                    "version":VERSION,
                    "status":result["status"],
                    "inbound_id":result["inbound_id"],
                    "ai_classification_used":True,
                    "company_identity_verified":False,
                    "public_search_results":result["search_results"][:4],
                    "search_errors":result["search_errors"][:2],
                    "actual_sent_ids":result["actual_sent_ids"],
                }
                connection.execute(
                    """UPDATE email_inquiry_intake SET reason=?,research_json=?,
                       updated_at=? WHERE inbound_id=? AND customer_id=?""",
                    (
                        "AI初步背调完成；客户采购意向已提取，公共邮箱主体身份与最终目的地待独立核实",
                        json.dumps(audit,ensure_ascii=False),
                        now_str(),result["inbound_id"],customer["id"],
                    ),
                )
            connection.commit()
            findings.append({"customer_id":customer["id"],
                             "status":"completed" if updated else "already_done",
                             "identity_verified":False,"outbound_sent":False})
        except Exception as exc:
            connection.rollback()
            findings.append({"customer_id":customer["id"],
                             "status":"failed","reason":type(exc).__name__+":"+str(exc)[:180]})
        finally:
            connection.close()
    return {
        "ok":True,"version":VERSION,"checked":len(rows),
        "completed":sum(x["status"]=="completed" for x in findings),
        "results":findings,"sends":False,"creates_outbox":False,
    }
