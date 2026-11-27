"""Manual CRM draft technical mailbox preflight (not SMTP mailbox probing).

Manual editor selection is authorization to use an address, NOT verification
that its domain receives mail. Only the CRM's evidenced human-created drafts
use this additional gate; AI drafts already follow their own contact rules.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any

import emailcheck as EC
import email_outbox_service as EOS
from db import now_str

_BAD_CONTACT_RESULTS={"退信","无MX","语法非法","封禁"}
_VALID_FOR=timedelta(hours=48)


def is_manual(conn, row: dict) -> bool:
    return EOS._verified_user_editor_origin(conn,row)


def _fingerprint(row: dict) -> str:
    addresses=EOS.recipient_addresses(row)
    # Do not equate a malformed envelope (ignored by getaddresses) with an
    # empty valid address set.
    return hashlib.sha256(json.dumps({
        "to":row.get("to_addr") or "",
        "cc":row.get("cc") or "",
        "recipients":sorted(addresses),
    },ensure_ascii=False,sort_keys=True).encode()).hexdigest()


def _metadata(row: dict) -> dict:
    try:
        value=json.loads(row.get("ai_metadata_json") or "{}")
        return value if isinstance(value,dict) else {}
    except (TypeError,ValueError):
        return {}


def cached(row: dict,*,now: str|None=None) -> dict|None:
    report=_metadata(row).get("manual_address_verification")
    if not isinstance(report,dict) or report.get("envelope_fingerprint")!=_fingerprint(row):
        return None
    try:
        observed=datetime.strptime(str(report["checked_at"]),"%Y-%m-%d %H:%M:%S")
        current=datetime.strptime(now or now_str(),"%Y-%m-%d %H:%M:%S")
        if observed>current+timedelta(minutes=2) or current-observed>_VALID_FOR:
            return None
    except (ValueError,TypeError,KeyError):
        return None
    if report.get("status") not in {"ok","warning","blocked"}:
        return None
    return report


def evaluate(conn, row: dict,*,checker=None,now: str|None=None) -> dict:
    """Check exact current envelope. No test message, RCPT probe, or sending."""
    check=checker or EC.check
    addresses=EOS.recipient_addresses(row)
    results=[]
    for email in addresses[:20]:
        if email.endswith("@lanjingchemical.com"):
            internal=check(email,check_mx=False)
            valid=bool(internal.get("syntax_ok"))
            results.append({"email":email,"status":"internal" if valid else "blocked",
                            "reason":("公司内部抄送；无需外部 MX 查询" if valid
                                      else "内部抄送邮箱格式无效")})
            continue
        raw=check(email,check_mx=True)
        mx=str(raw.get("mx_status") or "")
        result=str(raw.get("result") or "")
        reason=str(raw.get("note") or "")[:260]
        status="ok" if result=="通过" and mx=="ok" else (
            "blocked" if result in {"语法非法","无MX"} or mx=="none"
            else "warning")
        contact=conn.execute(
            """SELECT verify_result,is_do_not_send FROM contacts
               WHERE customer_id=? AND lower(trim(email))=? LIMIT 1""",
            (row.get("customer_id"),email)).fetchone()
        if contact and (contact["is_do_not_send"] or
                        contact["verify_result"] in _BAD_CONTACT_RESULTS):
            status="blocked"
            reason="CRM 历史联系人存在禁止联系或永久核验失败记录"
        results.append({
            "email":email,"status":status,
            "syntax_ok":bool(raw.get("syntax_ok")),
            "mx_status":mx or None,
            "mx_records":list(raw.get("mx_records") or [])[:3],
            "reason":reason or ("MX 查验成功，但不能证明具体收件箱存在"
                               if status=="ok" else "无法确认 DNS/MX，请稍后重试"),
        })
    if not addresses or len(addresses)>20:
        results.append({"email":"","status":"blocked","reason":
                        "缺少有效收件人，或一次超过 20 个收件人"})
    status=("blocked" if any(x["status"]=="blocked" for x in results)
            else "warning" if any(x["status"]=="warning" for x in results)
            else "ok")
    return {
        "status":status,"checked_at":now or now_str(),
        "envelope_fingerprint":_fingerprint(row),
        "results":results,
        "meaning":"MX 正常仅表示域名可接收邮件，不能证明该具体邮箱存在或不会退信",
    }


def blocking_errors(report: dict) -> list[str]:
    return [
        "收件邮箱技术核验未通过："+str(item.get("email") or "收件人")
        +"（"+str(item.get("reason") or "地址不可达")+"）"
        for item in report.get("results",[]) if item.get("status")=="blocked"
    ]


def save(conn,row: dict,report: dict) -> None:
    """Save technical result only; never mutate recipients or approval hash."""
    metadata=_metadata(row)
    metadata["manual_address_verification"]=report
    conn.execute(
        """UPDATE email_outbox SET ai_metadata_json=?
           WHERE id=? AND status IN ('draft','awaiting_approval','approved')""",
        (json.dumps(metadata,ensure_ascii=False),row["id"]))


def before_approve(conn,row: dict,*,checker=None) -> tuple[dict|None,list[str]]:
    if not is_manual(conn,row):
        return None,[]
    report=cached(row)
    if not report:
        report=evaluate(conn,row,checker=checker)
        save(conn,row,report)
    return report,blocking_errors(report)


def before_send(conn,row: dict,*,checker=None) -> list[str]:
    if not is_manual(conn,row):
        return []
    report=cached(row) or evaluate(conn,row,checker=checker)
    return blocking_errors(report)
