"""Read-only administrator mail-gate audit and review funnel metrics.

Historical provider_copy_yield stores one latest state per customer/task;
its free-text reason is NOT proof of an actual policy violation. Unknown
legacy reasons stay explicitly unmapped, never silently invented.
"""
from __future__ import annotations
import datetime as dt
import math
import sqlite3
from zoneinfo import ZoneInfo
import lanjing_unified_mail_gate as GATE

_TZ=ZoneInfo("Asia/Shanghai")
_RULES=(
 ("G01-CUSTOMER","客户主体真实，未合并或停止","lanjing_initial_outreach_service"),
 ("G02-DNC","退订、禁联及确凿的永久无效邮箱","lanjing_initial_outreach_service"),
 ("G03-SENDER","本人发件账号及签名匹配","multi_sales_email_policy"),
 ("G04-GRADE","型号属于最新真实可售目录","first_touch_evidence_brief"),
 ("G04-MATERIAL","重要技术和供应承诺可核实","ai_material_claim_registry"),
 ("G05-QUOTE","正式报价及认证承诺有依据","commercial_request_coverage_service"),
 ("G06-THREAD","真实 RFC 线程和跟进阶段一致","lanjing_development_followup_service"),
 ("G07-APPROVAL","人工审批、附件及正文版本有效","email_outbox_service"),
 ("G08-SMTP","SMTP 幂等、未知投递禁止重发","router_email"))

_RECOVERY={
 "G01":"核实公司主体与最新 CRM 状态，修正后重新审批",
 "G02":"检查明确退订、退信或原始禁联证据；禁止直接绕过真实禁联",
 "G03":"核验本人发件账号和 CRM 签名设置，保存新版本后重审",
 "G04":"核对真实可售产品库与具体技术来源，修正不实承诺后重审",
 "G05":"补齐实际报价、贸易条件、认证和技术确认，重新批准当前版本",
 "G06":"核查真实已发邮件的 Message-ID、收件人、线程和任务状态",
 "G07":"重新保存与核对附件，取得当前正文哈希对应的人工审批",
 "G08":"先查 SMTP/消息收据和同待办已发送记录，不能直接重试未知投递",
}

_RULE_TERMS=(
 ("G02",("禁联","禁止发送","退信","无mx","退订","do_not_send")),
 ("G03",("签名","发件账号","发件身份","sender identity","邮箱账户")),
 ("G04",("不在澜晶","型号","seller_grade","supplier_manufacturer_claim")),
 ("G05",("报价","价格占位","reach","or/注册","认证","sds","coa")),
 ("G06",("线程","in-reply-to","references","关联待办","followup")),
 ("G07",("审批","approved","content_hash","内容已变化","附件已变化")),
 ("G08",("smtp","重复发送","已发送记录","已由另一邮件")),
 ("G01",("客户已","客户状态","客户主体","关联客户不存在","客户已合并")),
)


def classify_preflight(errors, *, row:dict, stage="send_preflight"):
    """Pure, conservative mapping; raw original error always retained.

    Unknown or mixed-language reasons remain UNMAPPED (never fake proof).
    This adds audit metadata; it does not replace existing send guards.
    """
    import lanjing_unified_mail_gate as GATE
    findings=[]
    for error in errors or []:
        reason=str(error or "")[:450]
        lowered=reason.lower()
        domains=[gid for gid,terms in _RULE_TERMS if any(t in lowered for t in terms)]
        if not domains:
            findings.append({"rule_id":"UNMAPPED","stage":stage,
                "decision":"hard_stop","reason":reason,
                "evidence_ref":str(row.get("id") or ""),
                "recovery":"请管理员核实原始错误与执行模块，暂不自动重试",
                "version":GATE.VERSION})
            continue
        # A multi-domain error has no single trustworthy owner. Map it to
        # UNMAPPED rather than inventing a precise rule proof.
        gid=domains[0] if len(domains)==1 else "UNMAPPED"
        if gid=="UNMAPPED":
            findings.append({"rule_id":gid,"stage":stage,
                "decision":"hard_stop","reason":reason,
                "evidence_ref":str(row.get("id") or ""),
                "recovery":"需要核对多个业务事实后确定真实门禁",
                "version":GATE.VERSION})
        else:
            found=GATE.hard_fact(gid+"-PREFLIGHT",stage,reason,
                evidence_ref=f"email_outbox:{row.get('id') or 'missing'}",
                recovery=_RECOVERY[gid])
            findings.extend(GATE.serialize([found]))
    return findings


def explain_refusal(errors, *, row:dict, stage:str, persist=False,
                    max_chars=2400, conn=None):
    """Same factual verdict and Rule ID for CRM and bound-personal routes.

    Persistence only happens for an actual attempted approval/dispatch, not
    for a read-only preview or synthetic test connection. Audit failure does
    not turn a blocked mail into a permitted mail.
    """
    findings=classify_preflight(errors,row=row,stage=stage)
    if persist and findings:
        import lanjing_mail_gate_event_log as EVENTS
        evidence_revision=''
        if conn is not None:
            try:evidence_revision=GATE.factual_review_key(conn,row)
            except (ValueError,TypeError,sqlite3.Error):pass
        EVENTS.record(findings,row=row,stage=stage,
                      evidence_revision=evidence_revision)
    return '；'.join(
        f"[{item['rule_id']}] {item['reason']}（{item['recovery']}）"
        for item in findings)[:max_chars]

def rule_registry():
    return [{"rule_id":rid,"domain":GATE.DOMAINS[rid[:3]],
             "description":title,"owner_service":source,
             "decision":"hard_stop","version":GATE.VERSION,
             "required_evidence":"最新 CRM 客户/联系人/正文哈希与执行模块可核实记录",
             "recovery":_RECOVERY[rid[:3]]}
            for rid,title,source in _RULES]

def _legacy_rule(reason):
    r=str(reason or "").casefold()
    if "缺少本人邮箱签名核验数据库连接" in r:return "G03-SENDER"
    if "unknown_product" in r or "unapproved_focus_grade" in r:
        return "G04-GRADE"
    if "unverified_customer_demand" in r or "low_confidence" in r:
        return "LEGACY-RETIRED-STYLE"
    if "provider_risk_flags" in r or "copy_policy" in r:
        return "LEGACY-REVIEW-REQUIRED"
    if "provider_error" in r or "provider_unavailable" in r:
        return "LEGACY-PROVIDER"
    return "LEGACY-UNMAPPED"

def snapshot(conn,*,days=7,page=1,page_size=25,search=""):
    days=max(1,min(int(days),30));page=max(1,min(int(page),100000))
    page_size=max(1,min(int(page_size),50))
    since=(dt.datetime.now(_TZ)-dt.timedelta(days=days)).strftime(
        "%Y-%m-%d %H:%M:%S")
    query=str(search or "").strip()[:100]
    like="%"+query.replace("%","\\%").replace("_","\\_")+"%"
    where="last_attempt_at>=? AND (customer_id LIKE ? ESCAPE '\\' OR task_name LIKE ? ESCAPE '\\' OR reason LIKE ? ESCAPE '\\')"
    params=(since,like,like,like)
    count=conn.execute("SELECT COUNT(*) FROM provider_copy_yield WHERE "+where,
                       params).fetchone()[0]
    rows=[dict(x) for x in conn.execute(
        "SELECT customer_id,task_name,guard_version,last_outcome,reason,"
        "last_attempt_at,rejected_count,attempt_count,accepted_count,drafted_count "
        "FROM provider_copy_yield WHERE "+where+
        " ORDER BY last_attempt_at DESC,customer_id LIMIT ? OFFSET ?",
        params+(page_size,(page-1)*page_size)).fetchall()]
    for row in rows:
        row["rule_id"]=_legacy_rule(row["reason"])
        row["is_legacy_unstructured"]=True
    grouped=[dict(x) for x in conn.execute(
        "SELECT last_outcome,COUNT(*) count FROM provider_copy_yield "
        "WHERE last_attempt_at>=? GROUP BY last_outcome ORDER BY count DESC",
        (since,)).fetchall()]
    calls=conn.execute("SELECT COUNT(*) FROM provider_call_audit WHERE started_at>=?",
                       (since,)).fetchone()[0]
    drafts=conn.execute("SELECT COUNT(*) FROM email_outbox WHERE created_at>=?",
                        (since,)).fetchone()[0]
    pending=conn.execute("SELECT COUNT(*) FROM email_outbox WHERE created_at>=? "
                         "AND status='awaiting_approval'",(since,)).fetchone()[0]
    sent=conn.execute("SELECT COUNT(*) FROM email_outbox WHERE sent_at>=? "
                      "AND status IN ('sent','sent_archive_failed')",
                      (since,)).fetchone()[0]
    return {"ok":True,"read_only":True,"days":days,"since":since,
            "page":page,"page_size":page_size,"total":count,
            "pages":max(1,math.ceil(count/page_size)),"search":query,
            "rules":rule_registry(),"rows":rows,"legacy_outcomes":grouped,
            "funnel":{"provider_calls":calls,"drafts_created":drafts,
                      "current_pending_created_since":pending,"sent_since":sent},
            "limitations":[
             "历史拒稿表仅保留每客户每入口最新状态，不是全部历史命中",
             "旧自由文本拒稿的规则编号无法确定时显示 LEGACY-UNMAPPED",
             "待审表示窗口内创建且当前仍待审，并非历史曾待审总量"]}
