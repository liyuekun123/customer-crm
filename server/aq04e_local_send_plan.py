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


def proposed(country,tz=None,ref=None):
    zone=SV.tz_for(country,tz)
    if not zone:raise ValueError("国家或时区无法核实，暂停安排首次开发信")
    local_tz=ZoneInfo(zone)
    now=ref or dt.datetime.now(ZONE_BJ)
    if now.tzinfo is None:now=now.replace(tzinfo=ZONE_BJ)
    local_now=now.astimezone(local_tz)
    earliest=local_now+MIN_LEAD
    start_hour,start_min=SV.EMAIL_LOCAL_HHMM
    cutoff_hour,cutoff_min=SV.EMAIL_LATEST_LOCAL_HHMM
    for delta in range(15):
        day=local_now.date()+dt.timedelta(days=delta)
        if SV.next_workday(day,country)!=day:
            continue
        opening=dt.datetime.combine(day,dt.time(start_hour,start_min),local_tz)
        cutoff=dt.datetime.combine(day,dt.time(cutoff_hour,cutoff_min),local_tz)
        target=_ceil_minutes(max(opening,earliest),SV.EMAIL_ROUND_MINUTES)
        if target>cutoff:
            continue
        return {"tz":zone,"country":country,
                "send_local":target.strftime("%Y-%m-%d %H:%M"),
                "send_at_beijing":target.astimezone(ZONE_BJ).strftime("%Y-%m-%d %H:%M"),
                "local_date":target.date().isoformat(),
                "reason":"客户当地工作日09:00起取最早可执行时段（不晚于16:00），留至少15分钟缓冲；自动处理周末与夏令时",
                "policy":POLICY}
    raise ValueError("无法找到合适的工作日发送时间")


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
    zone=SV.tz_for(item["country"],item["tz"])
    when=str(row.get("send_at_beijing") or "").strip()
    if not zone or not when:
        return ["客户时区或计划发送时间缺失"]
    try:
        bj=dt.datetime.fromisoformat(when).replace(tzinfo=ZONE_BJ)
        local=bj.astimezone(ZoneInfo(zone))
        if not SV.is_workday(local.date(), item["country"]) or not dt.time(9,0) <= local.time() <= dt.time(16,0):
            return ["客户当地时间不在工作日09:00–16:00安全窗口，禁止定时发送"]
        if bj < dt.datetime.now(ZONE_BJ)+dt.timedelta(minutes=2):
            return ["计划时间已过或太近，请重新计算当地工作日时间并重新审批"]
    except (ValueError,TypeError,OverflowError):
        return ["计划发送时间格式或客户时区无效"]
    return []
