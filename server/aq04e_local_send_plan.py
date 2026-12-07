"""AQ-04 first-touch: earliest safe time from 09:00 to 16:00 client-local.

Before business hours use 09:00 (when there is enough lead); inside business
hours use the nearest future 5-minute slot with a 15-minute dispatch buffer.
After 16:00 or on weekends choose next workday 09:00. DST is handled by
IANA zoneinfo. Preparing plans never approves or dispatches a message.
"""
from __future__ import annotations
import datetime as dt
from zoneinfo import ZoneInfo
import json
import services as SV

ZONE_BJ=ZoneInfo("Asia/Shanghai")
POLICY="aq04g-earliest-client-business-hours-v1"
MIN_LEAD=dt.timedelta(minutes=SV.EMAIL_MIN_LEAD_MINUTES)
PILOT_IDS=frozenset({"PRO-0008","PRO-0020","PRO-0026"})


def _ceil_minutes(value:dt.datetime,round_minutes:int)->dt.datetime:
    """Round to the next whole N-minute clock slot, never earlier than value."""
    rounded=value.replace(second=0,microsecond=0)
    if rounded < value:
        rounded+=dt.timedelta(minutes=1)
    extra=(-rounded.minute) % round_minutes
    return rounded+dt.timedelta(minutes=extra)


def proposed(country,tz=None,ref=None,*,conn=None,mailbox_account_id=None,owner_user_id=None,exclude_email_id=None,rng=None,defer_on_collision_error=False):
    zone=SV.tz_for(country,tz)
    inferred_tz=False
    tz_source="customer_field"
    if not zone:
        import customer_timezone_inference as TZ_INFER
        geo=TZ_INFER.infer_customer_geo({"country":country,"tz":tz},allow_fallback=True)
        if geo and geo.get("tz"):
            zone=geo["tz"]
            country=geo.get("country") or country
            inferred_tz=bool(geo.get("inferred"))
            tz_source=str(geo.get("source") or "fallback_default_europe_berlin")
    if not zone:raise ValueError("国家或时区无法核实，暂停安排首次开发信")
    local_tz=ZoneInfo(zone)
    now=ref or dt.datetime.now(ZONE_BJ)
    if now.tzinfo is None:now=now.replace(tzinfo=ZONE_BJ)
    local_now=now.astimezone(local_tz)
    target=SV.pick_natural_local_send_time(country,zone,local_now,rng=rng)
    if conn is not None:
        try:
            target=SV.avoid_mailbox_collisions(
                conn,target,country,zone,
                mailbox_account_id=mailbox_account_id,
                owner_user_id=owner_user_id,
                exclude_email_id=exclude_email_id,
                rng=rng,
            )
        except SV.CollisionCheckError as exc:
            if not defer_on_collision_error:
                raise
            return {
                "tz": zone, "country": country,
                "send_local": None, "send_at_beijing": None, "local_date": None,
                "reason": "collision_check_retry_needed",
                "collision_retry_needed": True,
                "collision_error": str(exc),
                "policy": POLICY,
            }
    return {"tz":zone,"country":country,
            "send_local":target.strftime("%Y-%m-%d %H:%M"),
            "send_at_beijing":target.astimezone(ZONE_BJ).strftime("%Y-%m-%d %H:%M"),
            "local_date":target.date().isoformat(),
            "reason":"客户当地工作日09:00–16:00；提前排程随机09:30–10:00，窗口内当前+6~15分钟自然分钟，同邮箱错开3~8分钟",
            "collision_retry_needed": False,
            "inferred_tz": inferred_tz,
            "tz_source": tz_source,
            "policy":POLICY}


def is_pilot_meta(metadata):
    try:
        v=json.loads(metadata) if isinstance(metadata,str) else metadata
        return bool(isinstance(v,dict) and v.get("aq04d_candidate_id") in PILOT_IDS)
    except (ValueError,TypeError):
        return False


def dispatch_errors(conn,row,action):
    """Extra hard gate at SMTP handoff, only for AQ-04 pilot messages."""
    if not is_pilot_meta(row.get("ai_metadata_json")):
        return []
    if action in ("send_now","send_now_expired"):
        return ["AQ-04首封开发禁止立即发送；请按客户当地工作时间定时发送"]
    if action != "schedule":
        return []
    item=conn.execute("SELECT country,tz FROM customers WHERE id=?",(row.get("customer_id"),)).fetchone()
    if not item:
        return ["客户资料不存在，不能确认当地工作时间"]
    effective_country=item["country"]
    zone=SV.tz_for(effective_country,item["tz"])
    if not zone:
        import customer_timezone_inference as TZ_INFER
        inferred=TZ_INFER.resolve_for_customer(
            conn,row.get("customer_id"),to_addr=row.get("to_addr"),allow_fallback=True
        )
        if inferred and inferred.get("tz"):
            zone=inferred["tz"]
            effective_country=inferred.get("country") or effective_country
    when=str(row.get("send_at_beijing") or "").strip()
    if not zone or not when:
        return ["客户时区或计划发送时间缺失"]
    try:
        bj=dt.datetime.fromisoformat(when).replace(tzinfo=ZONE_BJ)
        local=bj.astimezone(ZoneInfo(zone))
        if not SV.is_workday(local.date(), effective_country) or not dt.time(9,0) <= local.time() <= dt.time(16,0):
            return ["客户当地时间不在工作日09:00–16:00安全窗口，禁止定时发送"]
        if bj < dt.datetime.now(ZONE_BJ)+dt.timedelta(minutes=2):
            return ["计划时间已过或太近，请重新计算当地工作日时间并重新审批"]
    except (ValueError,TypeError,OverflowError):
        return ["计划发送时间格式或客户时区无效"]
    return []
