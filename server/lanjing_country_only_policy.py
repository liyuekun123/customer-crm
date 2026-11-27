"""Lanjing owner-approved country-only COMPANY admission policy (2026-10-28).

Luoke archival restrictions are historical evidence, not Lanjing account
exclusions. This does not override recipient opt-outs, verified bounces,
same-company deduplication, sender hours or mandatory human email approval.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from services import log_change

VERSION="lanjing-country-only-v2"
MIGRATION_REASON="需审查洛可历史联系限制（不代表澜晶已接触）"
EXCLUDED_COUNTRY_REASON="澜晶客户准入政策：仅排除中国、俄罗斯、伊朗"
BLOCKED=re.compile(
    r"^(?:中国|中国大陆|中华人民共和国|china|mainland china|prc|"
    r"people'?s republic of china|cn|俄罗斯|俄罗斯联邦|俄联邦|"
    r"russia|russian federation|ru|伊朗|iran|islamic republic of iran|ir)$",re.I)


def country_blocked(country: str | None) -> bool:
    return bool(BLOCKED.fullmatch(str(country or "").strip()))


def _canonical_match(conn, row):
    """Only merge proven same-country name/domain; never use vague similarity."""
    domain=str(row["domain"] or "").strip().lower()
    name=str(row["norm_name"] or "").strip().lower()
    if not name and not domain:
        return None
    candidates=conn.execute(
        """SELECT c.id,c.name,c.country,c.domain,c.norm_name,
                  COUNT(e.id) confirmed_sent
           FROM customers c LEFT JOIN email_outbox e ON e.customer_id=c.id
               AND e.status IN ('sent','sent_archive_failed')
               AND e.sent_at IS NOT NULL
           WHERE c.id<>? AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND LOWER(TRIM(COALESCE(c.country,'')))=
                 LOWER(TRIM(COALESCE(?,'')))
             AND ((?<>'' AND LOWER(TRIM(COALESCE(c.domain,'')))=?)
               OR (?<>'' AND LOWER(TRIM(COALESCE(c.norm_name,'')))=?))
           GROUP BY c.id ORDER BY confirmed_sent DESC,c.id""",
        (row["id"],row["country"],domain,domain,name,name),
    ).fetchall()
    return candidates[0]["id"] if candidates else None


def plan(conn):
    """Read-only plan. All old Luoke restriction reasons are ignored."""
    release=[];exclude=[];aliases=[];missing=[]
    rows=conn.execute(
        """SELECT id,name,country,domain,norm_name,status,excluded,
                  exclude_reason,merged_into,lifecycle_state,lifecycle_source
           FROM customers ORDER BY id"""
    ).fetchall()
    for row in rows:
        x=dict(row)
        if x["merged_into"]:
            continue  # An alias is not a second company/prospect.
        if country_blocked(x["country"]):
            if not x["excluded"] or x["exclude_reason"]!=EXCLUDED_COUNTRY_REASON:
                exclude.append(x)
            continue
        if not str(x["country"] or "").strip():
            if (x["excluded"] and x["exclude_reason"]==MIGRATION_REASON):
                missing.append(x)
            continue  # Research identity first; never invent country.
        if x["excluded"] and x["exclude_reason"]==MIGRATION_REASON:
            canonical=_canonical_match(conn,x)
            if canonical:
                aliases.append({**x,"canonical_id":canonical})
            else:
                release.append(x)
    return {"ok":True,"version":VERSION,"read_only":True,
            "release":release,"country_exclude":exclude,
            "merge_aliases":aliases,"unknown_country":missing,
            "counts":{"release":len(release),"country_exclude":len(exclude),
                      "merge_aliases":len(aliases),
                      "unknown_country":len(missing)}}


def reconcile(conn, *, actor="authenticated_owner_country_admission",
              owner_confirmed=False):
    """Apply only after explicit authenticated owner approval, never in a Worker."""
    if not owner_confirmed or actor != "authenticated_owner_country_admission":
        raise PermissionError("Country admission changes require explicit CRM owner approval")
    result=plan(conn)
    if not any(result["counts"].values()):
        return {"ok":True,"version":VERSION,"released":[],"excluded":[],
                "merged":[],"unknown":[],"sent":False}
    from lanjing_country_release_service import register_new_country_authorization
    now=datetime.now(timezone.utc).isoformat(timespec="seconds")
    released=[];excluded=[];merged=[];unknown=[]
    for row in result["release"]:
        if not conn.execute(
            """UPDATE customers SET excluded=0,exclude_reason=NULL,
               status='待开发',lifecycle_state='prospect',
               lifecycle_source=?,lifecycle_updated_at=?,updated_at=?
               WHERE id=? AND excluded=1 AND exclude_reason=? AND
                     COALESCE(merged_into,'')=''""",
            (VERSION,now,now,row["id"],MIGRATION_REASON)).rowcount:
            continue
        log_change(conn,"customers",row["id"],"excluded",1,0,
            actor=actor,reason="用户澜晶独立客户政策：只按中国/俄罗斯/伊朗排除；"
                  "洛可历史禁联不再决定公司级资格；实际外发仍审核")
        # Reuse a stable permission ledger; source evidence remains archived.
        link=conn.execute(
            "SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
            (row["id"],)).fetchone()
        if link:
            register_new_country_authorization(
                conn,customer_id=row["id"],country=row["country"],
                legacy_customer_id=link[0],actor=actor,now=now)
        released.append(row["id"])
    for row in result["merge_aliases"]:
        if conn.execute(
            """UPDATE customers SET merged_into=?,excluded=1,
               exclude_reason=?,lifecycle_state='stopped',
               lifecycle_source=?,lifecycle_updated_at=?,updated_at=?
               WHERE id=? AND excluded=1 AND exclude_reason=?
                 AND COALESCE(merged_into,'')=''""",
            (row["canonical_id"],"已合并到澜晶主档 "+row["canonical_id"],
             VERSION,now,now,row["id"],MIGRATION_REASON)).rowcount:
            log_change(conn,"customers",row["id"],"merged_into",None,
                row["canonical_id"],actor=actor,
                reason="同国家且同域名/名称的现有澜晶主档；合并防止重复开发发信")
            # Alias-only research has no separate commercial owner. Keep the
            # original task audit record, but remove dead overdue queue work.
            for task in conn.execute(
                """SELECT id FROM tasks WHERE customer_id=? AND status='open'
                   AND task_type IN ('lanjing_existing_entity_check',
                     'lanjing_existing_country_research',
                     'lanjing_existing_product_application_research',
                     'lanjing_existing_contact_replacement')
                   AND COALESCE(is_send,0)=0""",(row["id"],)
            ).fetchall():
                conn.execute(
                    """UPDATE tasks SET status='cancelled',
                       processing_state='merged_into_canonical',
                       action=?,done_at=?,updated_at=?
                       WHERE id=? AND status='open'""",
                    ("重复客户已归并到澜晶主档 "+row["canonical_id"],
                     now,now,task["id"]))
                log_change(conn,"tasks",task["id"],"status","open",
                    "cancelled",actor=actor,
                    reason="重复主体研究被主客户档案吸收；不重复调研和外发")
            merged.append({"id":row["id"],"canonical_id":row["canonical_id"]})
    for row in result["country_exclude"]:
        approval_id=None
        if not row["excluded"]:
            # Preserve the open-customer SQLite trigger via a single-use
            # human decision, never by disabling protection.
            from lanjing_open_customer_guard import approve_human,consume
            approval_id=approve_human(
                conn,row["id"],"exclude",actor="human_authenticated",
                reason="CRM 负责人批准澜晶国家准入：仅排除中国、俄罗斯、伊朗")
        if conn.execute(
            """UPDATE customers SET excluded=1,exclude_reason=?,
               lifecycle_state='do_not_contact',lifecycle_source=?,
               lifecycle_updated_at=?,updated_at=?
               WHERE id=? AND COALESCE(merged_into,'')=''""",
            (EXCLUDED_COUNTRY_REASON,VERSION,now,now,row["id"])).rowcount:
            log_change(conn,"customers",row["id"],"excluded",
                row["excluded"],1,actor=actor,
                reason="澜晶仅排除中国、俄罗斯、伊朗客户；无发送动作")
            if approval_id is not None:
                consume(conn,approval_id)
            excluded.append(row["id"])
    for row in result["unknown_country"]:
        if conn.execute(
            """UPDATE customers SET excluded=0,exclude_reason=NULL,
               status='待背调',lifecycle_state='research',
               lifecycle_source=?,lifecycle_updated_at=?,updated_at=?
               WHERE id=? AND excluded=1 AND exclude_reason=?""",
            (VERSION,now,now,row["id"],MIGRATION_REASON)).rowcount:
            log_change(conn,"customers",row["id"],"excluded",1,0,
                actor=actor,reason="国别未知转入自主核实；未确认国家前禁止发送")
            unknown.append(row["id"])
    return {"ok":True,"version":VERSION,"released":released,
            "excluded":excluded,"merged":merged,"unknown":unknown,
            "sent":False}
