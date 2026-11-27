"""Read-only email preflight for CRM Tools, never SMTP or outbound mail.

MX is a domain-level check; it does not prove a specific mailbox exists.
"""
from __future__ import annotations

import re
import emailcheck as EC


_UNKNOWN_RECIPIENT = re.compile(
    r"\b5\.1\.(?:1|10)\b|user unknown|unknown user|no such user|"
    r"mailbox not found|recipient (?:address )?not found|"
    r"email address could not be found|"
    r"email account that you tried to reach does not exist|"
    r"no existe ese usuario(?: en este dominio)?|"
    r"usuario (?:no existe|desconocido)", re.I)
_FULL = re.compile(r"\b[45]\.2\.2\b|out of storage space|quota exceeded|mailbox (?:is )?full|over quota",re.I)
_ROUTING = re.compile(r"\b5\.4\.14\b|hop count exceeded|mail loop|routing loop",re.I)
_POLICY = re.compile(
    r"\b5\.7\.\d+\b|spamhaus|blocklist|blacklist|sender domain.*reject|"
    r"sender reputation",re.I)
_SMTP_CODE = re.compile(r"\b[245]\d\d\b")


def _safe_bounce_evidence(row) -> dict:
    """Share transport reason only, not another user's email or mailbox."""
    status=str(row["status_code"] or "").strip()[:16]
    diagnostic=str(row["diagnostic"] or "")
    match_text=status+" "+diagnostic
    if _UNKNOWN_RECIPIENT.search(match_text):
        category,label,meaning=(
            "recipient_not_found","收件人不存在",
            "收件服务器提示该账号不存在，请改用已核实的有效地址")
    elif _FULL.search(match_text):
        category,label,meaning=(
            "mailbox_full","收件邮箱已满",
            "收件箱容量不足，不能据此认定邮箱不存在")
    elif _ROUTING.search(match_text):
        category,label,meaning=(
            "routing_failure","服务器路由故障",
            "邮件转发或路由异常，不属于已确认的邮箱不存在")
    elif _POLICY.search(match_text):
        category,label,meaning=(
            "sender_policy_rejection","发件信誉或邮件策略拒收",
            "收件服务器拦截发件方或邮件内容，不代表收件人不存在")
    else:
        category,label,meaning=(
            "other_delivery_failure","其他投递失败",
            "现有投递错误不足以判断收件账号是否存在")
    code=_SMTP_CODE.search(diagnostic)
    return {
        "category":category,"label":label,"explanation":meaning,
        "smtp_reply_code":code.group(0) if code else None,
        "dsn_status":status or None,
        "occurred_at":str(row["bounced_at"] or "")[:19],
    }


def inspect(conn, address: str, *, checker=None) -> dict:
    address=str(address or "").strip()
    if not address or len(address)>254 or any(c in address for c in "\r\n\t,;<>"):
        return {
            "email":address[:254], "status":"blocked", "syntax_ok":False,
            "label":"地址格式无效", "reason":"请输入一个完整的邮箱地址，例如 sales@example.com",
            "mx_status":None, "mx_records":[],
            "known_permanent_bounces":0, "known_suppressed_contacts":0,
            "known_temporary_failures":0,
            "recipient_not_found_count":0, "bounce_reasons":[],
            "matched_contacts":0, "public_domain":False,
            "mailbox_exists_confirmed":False, "sent":False, "crm_changed":False,
        }
    local,domain=EC.split_addr(address)
    if not local or not domain or EC.is_placeholder_domain(domain):
        return {
            "email":address.lower(), "domain":domain,
            "status":"blocked", "syntax_ok":False,
            "label":"地址格式无效",
            "reason":"地址格式不正确，或使用了无法投递的占位域名",
            "mx_status":None, "mx_records":[],
            "known_permanent_bounces":0, "known_suppressed_contacts":0,
            "known_temporary_failures":0,
            "recipient_not_found_count":0, "bounce_reasons":[],
            "matched_contacts":0, "public_domain":False,
            "mailbox_exists_confirmed":False, "sent":False, "crm_changed":False,
        }
    value=(checker or EC.check)(address,check_mx=True)
    syntax_ok=bool(value.get("syntax_ok"))
    if syntax_ok:
        normalized=(local+"@"+domain).lower()
        linked=conn.execute(
            """SELECT COUNT(*) n,
                      COALESCE(SUM(CASE WHEN is_do_not_send=1
                         OR verify_result IN ('退信','封禁','语法非法')
                         THEN 1 ELSE 0 END),0) suppressed
               FROM contacts WHERE lower(trim(email))=?""",
            (normalized,)).fetchone()
        bounced=conn.execute(
            """SELECT COUNT(*) FROM email_bounces
               WHERE lower(trim(recipient))=?
                 AND match_status IN ('applied','contact_only')
                 AND (status_code LIKE '5.%'
                      OR lower(coalesce(action,''))='failed')""",
            (normalized,)).fetchone()[0]
        rows=conn.execute(
            """SELECT status_code,diagnostic,bounced_at
               FROM email_bounces
               WHERE lower(trim(recipient))=?
                 AND match_status IN ('applied','contact_only')
                 AND (status_code LIKE '5.%'
                      OR lower(coalesce(action,''))='failed')
               ORDER BY bounced_at DESC,id DESC LIMIT 12""",
            (normalized,)).fetchall()
        bounce_reasons=[_safe_bounce_evidence(row) for row in rows]
        not_found=sum(r["category"]=="recipient_not_found" for r in bounce_reasons)
        observed=conn.execute(
            """SELECT COUNT(*) n, MAX(occurred_at) latest
               FROM email_temporary_delivery_failures
               WHERE recipient=?""",(normalized,)).fetchone()
        temporary=int(observed["n"] or 0)
        latest=observed["latest"]
        matches=int(linked["n"] if linked else 0)
        suppressed=int(linked["suppressed"] if linked else 0)
    else:
        matches=suppressed=bounced=temporary=not_found=0
        bounce_reasons=[]
        latest=None
    mx=value.get("mx_status")
    if not syntax_ok or value.get("result")=="语法非法":
        status,label,reason="blocked","地址格式无效",str(value.get("note") or "格式不正确")
    elif not_found:
        status,label,reason=(
            "blocked","CRM 已记录：收件人不存在",
            "该完整邮箱已有已确认的收件人不存在退信，所有已登录员工均可查看这项风险。"
            "域名 MX 正常不能推翻收件服务器的拒收证据")
    elif bounced:
        status,label,reason=(
            "blocked","CRM 已记录投递失败",
            "该完整邮箱地址已有投递失败，请查看服务器原因；"
            "并非所有 550 / 5xx 都表示收件人不存在")
    elif suppressed:
        status,label,reason=(
            "blocked","CRM 存在禁联记录",
            "该完整邮箱地址在已有联系人中存在禁联/失效标记；此工具不会解除该状态")
    elif mx=="none":
        status,label,reason=(
            "blocked","邮件服务器不可用",
            "域名无可用 MX（或声明不收邮件），退信风险高，请核实邮箱域名")
    elif mx=="error" or mx is None:
        status,label,reason=(
            "unknown","DNS 查询暂时无法确认",
            "DNS/MX 查询遇到暂时问题；不能据此认定邮箱不存在，建议稍后复查")
    elif temporary:
        status,label,reason=(
            "delivery_warning","已有临时投递失败记录",
            "CRM 已记录该完整地址的临时投递错误（4xx），MX 正常不能抵消该风险。"
            "这不是永久失效的证据，建议稍后核查恢复情况")
    elif mx=="ok":
        status,label,reason=(
            "domain_ready","域名 MX 正常 · 邮箱投递未确认",
            "MX 正常只说明域名配置了邮件服务器；具体邮箱账号和实际投递仍未确认。"
            "未发现已收录退信不等于从未退信，历史覆盖取决于 CRM 邮箱同步范围")
    else:
        status,label,reason=(
            "unknown","无法确认邮件可达性","请检查域名与 DNS 配置")
    return {
        "email":address.lower(), "domain":domain,
        "status":status, "label":label, "reason":reason,
        "syntax_ok":syntax_ok, "mx_status":mx,
        "mx_records":list(value.get("mx_records") or [])[:5],
        "public_domain":bool(value.get("is_public")),
        "matched_contacts":matches,
        "known_suppressed_contacts":suppressed,
        "known_permanent_bounces":int(bounced),
        "recipient_not_found_count":int(not_found),
        "bounce_reasons":bounce_reasons[:5],
        "known_temporary_failures":int(temporary),
        "latest_temporary_failure":latest,
        "history_complete":False,
        "mailbox_exists_confirmed":False,
        "sent":False, "crm_changed":False,
    }
