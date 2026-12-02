"""Inventory and safe company-data reads for ALL original CRM Tools tabs.

No database writes, no arbitrary SQL, no privilege escalation. Each tab is
present and reports precise capability state. Company records are shared;
personal channel secrets, raw provider config and backup files are NOT.
"""
from __future__ import annotations
import sqlite3
import multi_sales_private_channels as PRIVATE

ORIGINAL_TOOLS=(
 ("dossier","资料台账"),("quotes","报价台账"),("gaps","字段补全"),
 ("dups","重复合并"),("country-admission","国家准入"),
 ("products","产品库"),("imports","导入审计"),
 ("customer-intake","客户接入"),("email-address-check","邮箱地址检查"),
 ("bounces","退信同步"),
 ("replies","客户回复"),("ai-replies","AI回复分析"),
 ("ai-provider","AI Provider"),("email-signature","邮件签名"),
 ("followups","半自动跟进"),("p1-history","P1 风险历史"),
 ("backups","备份"),
)
LABELS=dict(ORIGINAL_TOOLS)
# Columns are explicit; never return the underlying payload secrets or
# arbitrary body_text of unrelated emails, identity keys or filesystem paths.
READS={
 "dossier":("customers",("id","name","country","domain","status","priority","owner_user_id","excluded")),
 "quotes":("quotes",("id","customer_id","product_code","product_name","price","currency","incoterm","qty","created_at")),
 "gaps":("customers",("id","name","country","domain","status","owner_user_id")),
 "dups":("customers",("id","name","norm_name","domain","country","merged_into")),
 "country-admission":("customers",("id","name","country","excluded","exclude_reason","status")),
 "products":("products",("code","name","cas","category","applications","source")),
 "imports":("imports",("id","source_file","imported_at","rows_read","rows_created","rows_merged","rows_skipped")),
 "customer-intake":("crm_customer_intake",("id","name","domain","country","status","customer_id","owner_user_id","created_at")),
 "email-address-check":(None,()),
 "bounces":("email_bounces",("id","recipient","status_code","diagnostic","bounced_at","customer_id","match_status")),
 "replies":("events",("id","customer_id","subject","summary","occurred_at_bj","channel","direction")),
 "ai-replies":("email_reply_analysis",("id","customer_id","status","summary","suggested_intent","suggested_next_step","analyzed_at")),
 "ai-provider":("provider_call_audit",("id","task_name","provider_mode","model","status","started_at","finished_at")),
 "email-signature":("email_account_signatures",("account_id","version","show_logo","updated_at")),
 "followups":("email_followup_generation",("id","customer_id","task_id","status","block_reason","summary","generated_at")),
 "p1-history":("email_outbox",("id","customer_id","subject","status","delivery_status","needs_attention","updated_at")),
 "backups":(None,()),
}
DESCRIPTIONS={
 "dossier":"客户台账真实资料可共享查看；原版资料编辑、补档动作尚未通过跨员工授权。",
 "quotes":"公司报价记录共享读取；新增报价、批准及报价附件操作尚未开放。",
 "gaps":"可查看确实缺少国家/域名的客户；自动补全和写入仍未开放。",
 "dups":"可查看归并/重复候选事实；正式合并需要管理员确认和审计。",
 "country-admission":"可查看客户国家及排除状态；国家准入策略应用不可由只读员工执行。",
 "products":"查看 CRM 原产品库全部牌号与基本资料；添加、调整产品需要独立业务权限。",
 "imports":"查看已有导入流水；执行批量导入会改变真实客户库，仍需管理员授权。",
 "customer-intake":"查看公司客户接入申请；审批、建档及创建 Agent Token 尚未授权。",
 "email-address-check":"输入完整邮箱地址，查询 MX 以及所有账号共享的历史退信风险。不会发信，不会变更客户资料。",
 "bounces":"仅显示当前登录邮箱的退信；其他员工的邮件记录不可查看。",
 "replies":"仅显示当前登录邮箱的客户来信；公司客户资料共享不代表共享邮件。",
 "ai-replies":"仅显示当前登录邮箱相关的 AI 回复分析；其他员工邮件分析不可查看。",
 "ai-provider":"仅展示调用审计元数据；Provider 凭据、供应商设置和 Key 不共享。",
 "email-signature":"只列独立账号签名的版本元信息；不读取 Alex 的公司私有签名或个人密钥。",
 "followups":"仅显示当前邮箱已生成的邮件跟进记录；其他员工邮件操作不共享。",
 "p1-history":"仅显示当前邮箱的 P1 邮件风险和投递状态，不共享其他员工的邮件记录。",
 "backups":"正式数据库备份与恢复涉及全公司数据，必须由管理员执行。本员工身份无权读取备份文件或恢复数据库。",
}


PRIVATE_TOOLS=frozenset({"bounces","replies","ai-replies","email-signature",
                          "followups","p1-history"})


def read(conn:sqlite3.Connection,tool:str,*,limit:int=100,offset:int=0,
         user_id:str|None=None)->dict:
    if tool not in LABELS:
        raise ValueError("Unknown original tool")
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    result={"ok":True,"tool":tool,"label":LABELS[tool],
            "description":DESCRIPTIONS[tool],"read_only":True,
            "can_execute":False,"can_edit":False,"limit":limit,"offset":offset,
            "items":[],"total":0,"columns":[]}
    table,cols=READS[tool]
    if table is None:
        result["access"]=("self_service_readonly_check" if tool=="email-address-check"
                          else "admin_only")
        return result
    # Explicitly separate company business records from employee mailboxes.
    # A caller without a verified employee ID MUST NOT receive any mail rows.
    where=""
    args=[]
    if tool in PRIVATE_TOOLS:
        result["scope"]="current_employee_mailbox_only"
        if not user_id:
            result["access"]="verified_employee_identity_required"
            return result
        if tool=="email-signature":
            ids=PRIVATE.account_ids(conn,user_id)
            if not ids:
                result["access"]="independent_employee_mailbox_not_enabled"
                return result
            where=" WHERE account_id IN ("+",".join("?" for _ in ids)+")"
            args.extend(ids)
        else:
            if tool=="replies":predicate,params=PRIVATE.reply_event(conn,user_id,"e")
            elif tool=="ai-replies":predicate,params=PRIVATE.analyzed_reply(conn,user_id,"x")
            elif tool=="followups":predicate,params=PRIVATE.generated_followup(conn,user_id,"x")
            elif tool=="bounces":predicate,params=PRIVATE.email_row(conn,user_id,"x","email_bounces")
            else:predicate,params=PRIVATE.email_row(conn,user_id,"x","email_outbox")
            where=" WHERE "+predicate
            args.extend(params)
            if tool=="p1-history":
                where+=" AND (x.needs_attention=1 OR x.status='delivery_unconfirmed')"
    elif tool=="gaps":
        where=" WHERE COALESCE(country,'')='' OR COALESCE(domain,'')=''"
    elif tool=="dups":
        where=" WHERE COALESCE(merged_into,'')<>'' OR (norm_name IN (SELECT norm_name FROM customers WHERE norm_name<>'' GROUP BY norm_name HAVING COUNT(*)>1))"
    # Get schema via SQLite metadata to fail closed if an original table
    # changes, not silently omit whole tool or accidentally SELECT *.
    import database_access as DB_ACCESS
    fields=DB_ACCESS.table_columns(conn,table)
    if not set(cols).issubset(fields):
        raise RuntimeError("Original tool read projection needs schema review: "+tool)
    table_sql='"'+table+'"'
    alias=" x" if tool in PRIVATE_TOOLS and tool not in {"email-signature","replies"} else (
          " e" if tool=="replies" else "")
    result["total"]=conn.execute("SELECT COUNT(*) FROM "+table_sql+alias+where,args).fetchone()[0]
    selected=", ".join('"'+field+'"' for field in cols)
    pg_order="id" if "id" in fields else ("account_id" if "account_id" in fields else "1")
    order_clause=DB_ACCESS.sql_for(conn,sqlite="rowid DESC",pg=pg_order+" DESC")
    query=("SELECT "+selected+" FROM "+table_sql+alias+where+
            " ORDER BY "+order_clause+" LIMIT ? OFFSET ?")
    rows=conn.execute(query,(*args,limit,offset)).fetchall()
    result["items"]=[dict(row) for row in rows]
    result["columns"]=list(cols)
    result["access"]="employee_mailbox_private" if tool in PRIVATE_TOOLS else "company_shared_readonly"
    return result
