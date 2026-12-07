"""Shared Lanjing development-mail local-time safety policy.

Applies to initial prospecting, bounce replacement and new-thread follow-up,
not just three historical AQ-04 pilots. RFC-threaded replies to actual customer
inquiries remain separately actionable; all unsourced cold mails fail closed.
"""
from __future__ import annotations

import datetime as dt
import json
from zoneinfo import ZoneInfo

import services as SV
import aq04e_local_send_plan as PLAN

BJ=ZoneInfo("Asia/Shanghai")
POLICY="lanjing-development-local-hours-v1"


def is_development(row):
    """A new outbound conversation (without RFC/threaded inbound reply)."""
    # A follow-up replying to our OWN earlier outbound has In-Reply-To too:
    # only a proven, associated incoming customer message exempts a reply.
    return not str(row.get("reply_to_inbound_id") or "").strip()


def owner_manual_time(row):
    """Only an explicit CRM owner edit can opt a particular Beijing slot out.

    AI-proposed times, imported draft metadata and automatic replans have no
    such approval. The frozen wall time must still match the owner's choice.
    """
    try:
        meta=json.loads(row.get("ai_metadata_json") or "{}")
        marker=meta.get("owner_manual_send_time") if isinstance(meta,dict) else None
        return bool(isinstance(marker,dict)
            and marker.get("source")=="crm_authenticated_editor"
            and marker.get("beijing_time")==str(row.get("send_at_beijing") or "").strip()
            and (marker.get("owner")==row.get("sales_owner_user_id")
                 if row.get("mailbox_account_id") else marker.get("owner")=="crm_admin")
            and marker.get("confirmed_at"))
    except (TypeError,ValueError):
        return False


def next_plan(customer, ref=None, *, conn=None, contacts=None, to_addr=None,
              mailbox_account_id=None, owner_user_id=None, exclude_email_id=None, rng=None,
              defer_on_collision_error=False):
    if not customer:
        raise ValueError("找不到客户档案")
    country = customer.get("country")
    tz = customer.get("tz")
    inferred_meta = None
    if not SV.tz_for(country, tz):
        import customer_timezone_inference as TZ_INFER
        if conn is not None and customer.get("id"):
            inferred_meta = TZ_INFER.resolve_for_customer(
                conn, customer.get("id"), to_addr=to_addr, allow_fallback=True
            )
        else:
            inferred_meta = TZ_INFER.infer_customer_geo(
                customer, contacts=contacts, to_addr=to_addr, allow_fallback=True
            )
        if inferred_meta:
            country = inferred_meta.get("country") or country
            tz = inferred_meta.get("tz") or tz
    eff_owner = owner_user_id or customer.get("owner_user_id")
    plan = PLAN.proposed(
        country, tz, ref=ref, conn=conn,
        mailbox_account_id=mailbox_account_id,
        owner_user_id=eff_owner,
        exclude_email_id=exclude_email_id,
        rng=rng,
        defer_on_collision_error=defer_on_collision_error,
    )
    if inferred_meta and inferred_meta.get("inferred"):
        plan["inferred_tz"] = True
        plan["tz_source"] = inferred_meta.get("source")
    return plan


def plan_errors(conn,row,action,ref=None,*,repository=None):
    """Safety gate to run before approval and SMTP handoff."""
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not is_development(row):
        return []
    import lanjing_internal_delivery_selftest as SELFTEST
    if SELFTEST.is_selftest(row):
        evidence=SELFTEST.evidence_errors(row,store)
        if evidence:return evidence
        # Only a future scheduled test is allowed.  No send-now shortcut.
        if action in ('send_now','send_now_expired'):
            return ['内部投递测试必须人工批准并定时发送']
        raw=str(row.get('send_at_beijing') or '').strip()
        try:
            planned=dt.datetime.fromisoformat(raw.replace('T',' '))
            if planned.tzinfo is not None:raise ValueError('offset')
            now=ref or dt.datetime.now(BJ)
            if now.tzinfo is None:now=now.replace(tzinfo=BJ)
            if action in ('approve','schedule') and planned.replace(tzinfo=BJ)<=now+dt.timedelta(minutes=2):
                return ['内部投递测试计划时间已过期或太近']
        except (ValueError,TypeError,OverflowError):
            return ['内部投递测试计划时间无效']
        return []
    errors=[]
    # A manually authored answer to a proven first-party website inquiry
    # is customer-initiated. It does not require inventing the buyer's
    # country/time zone merely to approve a reply. Still require an
    # explicit future Beijing-local schedule, and never allow send-now.
    import lanjing_web_form_reply_evidence as WEB_REPLY
    if WEB_REPLY.verified_manual_form_response(conn,row,repository=store):
        if action in ("send_now","send_now_expired"):
            return ["官网询盘回复须由本人审批并确认定时，禁止立即发送"]
        raw=str(row.get("send_at_beijing") or "").strip()
        if not raw:
            return ["官网询盘回复缺少北京时间计划，请设定时间"]
        try:
            planned=dt.datetime.fromisoformat(raw.replace("T"," "))
            if planned.tzinfo is not None:raise ValueError("offset not allowed")
            beijing=planned.replace(tzinfo=BJ)
            now=ref or dt.datetime.now(BJ)
            if now.tzinfo is None:now=now.replace(tzinfo=BJ)
            if action=="schedule" and beijing<=now+dt.timedelta(minutes=2):
                return ["官网询盘回复计划已过期或太近，请重新设定北京时间"]
        except (ValueError,TypeError,OverflowError):
            return ["官网询盘回复计划时间格式无效"]
        return []
    if owner_manual_time(row):
        # A manually confirmed Beijing slot is not an automatic local-hours
        # proposal. Keep explicit approval, a valid wall clock, future
        # scheduling and durable no-duplicate transport proof intact.
        if action in ("send_now","send_now_expired"):
            return ["已人工指定北京时间，请按该时间定时发送"]
        try:
            planned=dt.datetime.fromisoformat(
                str(row.get("send_at_beijing") or "").strip().replace("T"," "))
            if planned.tzinfo is not None:raise ValueError("offset not allowed")
            current=ref or dt.datetime.now(BJ)
            if current.tzinfo is None:current=current.replace(tzinfo=BJ)
            if action in ("approve","schedule") and (
                    planned.replace(tzinfo=BJ)<=current+dt.timedelta(minutes=2)):
                return ["人工指定的北京时间已过期或太近，请重新设定未来时间"]
        except (ValueError,TypeError,OverflowError):
            return ["人工指定的北京时间格式无效"]
        return []
    cust=store.country(row.get("customer_id"))
    if not cust:
        return ["开发邮件缺少客户国家/时区，禁止发送"]
    effective_country = cust["country"]
    zone=SV.tz_for(cust["country"],cust["tz"])
    if not zone:
        import customer_timezone_inference as TZ_INFER
        inferred = TZ_INFER.resolve_for_customer(
            conn, row.get("customer_id"), to_addr=row.get("to_addr"),
            repository=store, allow_fallback=True,
        )
        if inferred and inferred.get("tz"):
            zone = inferred["tz"]
            effective_country = inferred.get("country") or effective_country
    if not zone:
        return ["开发邮件无法确认客户时区，禁止发送；请先核实国家或时区"]
    if action in ("send_now","send_now_expired"):
        return ["客户开发邮件必须按收件人当地工作时间定时，禁止立即发送"]
    raw=str(row.get("send_at_beijing") or "").strip()
    if not raw:
        return ["客户开发邮件缺少当地工作时间计划；请点击更新发送时间，重新批准"]
    try:
        localtz=ZoneInfo(zone)
        beijing=dt.datetime.fromisoformat(raw.replace("T"," ")).replace(tzinfo=BJ)
        local=beijing.astimezone(localtz)
        if not SV.is_workday(local.date(), effective_country):
            holiday_name = None
            try:
                import market_profile_policy as _MPP
                holiday_name = _MPP.key_holiday(local.date(), effective_country)
            except Exception:
                holiday_name = None
            if holiday_name:
                errors.append(f"客户当地 {local.date().isoformat()} 为法定节假日（{holiday_name}），请改到下一工作日发送")
            else:
                errors.append("客户开发邮件计划必须在客户当地工作日09:00–16:00内")
        elif not (dt.time(*SV.EMAIL_LOCAL_HHMM)<=local.time()<=dt.time(*SV.EMAIL_LATEST_LOCAL_HHMM)):
            errors.append("客户开发邮件计划必须在客户当地工作日09:00–16:00内")
        current=ref or dt.datetime.now(BJ)
        if current.tzinfo is None:current=current.replace(tzinfo=BJ)
        if action=="schedule" and beijing<=current+dt.timedelta(minutes=2):
            errors.append("计划已过期或太近，请更新到下一个客户当地工作时段重新批准")
    except (ValueError,TypeError,OverflowError):
        errors.append("计划发送时间或时区无法解析，禁止发送")
    return errors
