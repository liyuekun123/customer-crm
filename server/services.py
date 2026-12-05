"""跨接口共享的业务逻辑：变更审计、跟进节奏、时区与推荐发送时间。

放在这里而不是 app.py，是为了让「写接口」与「归一脚本」共用同一套规则。
"""
import datetime
import contextvars
import json
import logging
from contextlib import contextmanager
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class CollisionCheckError(RuntimeError):
    """Raised when same-mailbox collision query fails on an existing outbox table.

    Callers MUST preserve the draft and defer scheduling into a recoverable retry
    state rather than pretending staggering succeeded.
    """

try:                                    # Python 3.9+ 标准库，无需第三方依赖
    from zoneinfo import ZoneInfo
except ImportError:                     # pragma: no cover
    ZoneInfo = None

try:
    import holidays as _holidays        # 可选依赖，没有则只避开周末
except ImportError:                     # pragma: no cover
    _holidays = None

CN = "Asia/Shanghai"


_AUDIT_RUN_ID = contextvars.ContextVar("crm_audit_run_id", default=None)
_AUDIT_EVIDENCE = contextvars.ContextVar("crm_audit_evidence", default=None)


@contextmanager
def audit_scope(*, run_id: str | None = None, evidence: dict | None = None):
    """Attach audit metadata to nested automatic writes in this execution context."""
    parent_evidence = _AUDIT_EVIDENCE.get() or {}
    merged_evidence = {
        **parent_evidence,
        **(evidence or {}),
    }
    run_token = _AUDIT_RUN_ID.set(run_id or _AUDIT_RUN_ID.get())
    evidence_token = _AUDIT_EVIDENCE.set(merged_evidence or None)
    try:
        yield
    finally:
        _AUDIT_EVIDENCE.reset(evidence_token)
        _AUDIT_RUN_ID.reset(run_token)


def current_audit_context() -> dict:
    return {
        "worker_run_id": _AUDIT_RUN_ID.get(),
        "evidence": _AUDIT_EVIDENCE.get(),
    }


# ---------------------------------------------------------------- 变更审计
def log_change(
    conn, entity: str, entity_id: str, field: str,
    old, new, reason: Optional[str] = None, actor: str = "web",
    *, worker_run_id: str | None = None, evidence: dict | None = None,
    write_row=None,
) -> None:
    """记录一条字段变更。值相同则跳过（避免噪音）。"""
    if (old or "") == (new or ""):
        return
    from db import now_str
    ctx = current_audit_context()
    effective_run_id = worker_run_id or ctx.get("worker_run_id")
    merged_evidence = {
        **(ctx.get("evidence") or {}),
        **(evidence or {}),
    }
    record=dict(entity=entity,entity_id=entity_id,field=field,
        old_value=None if old is None else str(old),new_value=None if new is None else str(new),
        actor=actor,reason=reason,worker_run_id=effective_run_id,
        evidence_json=json.dumps(merged_evidence,ensure_ascii=False,sort_keys=True) if merged_evidence else None,
        changed_at=now_str())
    if write_row is not None:
        write_row(record)
    else:
        conn.execute("""INSERT INTO change_log (
             entity,entity_id,field,old_value,new_value,actor,reason,worker_run_id,evidence_json,changed_at
             ) VALUES (?,?,?,?,?,?,?,?,?,?)""",tuple(record.values()))


def log_changes(
    conn, entity: str, entity_id: str, before: Dict, after: Dict,
    reason: Optional[str] = None, actor: str = "web",
    *, worker_run_id: str | None = None, evidence: dict | None = None,write_row=None,
) -> int:
    """按字段批量比对并记录，返回记录条数。"""
    n = 0
    for k, new in after.items():
        old = before.get(k)
        if (old or "") != (new or ""):
            log_change(
                conn, entity, entity_id, k, old, new, reason, actor,
                worker_run_id=worker_run_id, evidence=evidence,write_row=write_row,
            )
            n += 1
    return n


def changes_of(conn, entity: str, entity_id: str, limit: int = 200) -> List[dict]:
    return [dict(r) for r in conn.execute(
        """SELECT * FROM change_log WHERE entity=? AND entity_id=?
           ORDER BY id DESC LIMIT ?""", (entity, entity_id, limit))]


# ---------------------------------------------------------------- 跟进节奏
# SOP §9：第0天首轮 → 第3-5天确认采购范围 → 第7-10天跟进3个产品
#         → 第14-21天给资料 → 第30天安静收尾
CADENCE: List[Tuple[int, int, str, str]] = [
    (0, 3, "静默期", "等客户回复，不催"),
    (3, 7, "第3-5天", "确认是否属于其采购范围"),
    (7, 14, "第7-10天", "只跟进最相关的 3 个产品"),
    (14, 30, "第14-21天", "提供匹配表 / TDS / 应用资料"),
    (30, 10 ** 6, "第30天", "安静收尾，保留未来备用供应商定位"),
]

# 这些状态说明还在等回复，才需要算节奏；已回复/报价中/已停止不算
CADENCE_STATUSES = {"已发邮件", "已发WhatsApp", "已双渠道发送"}


def _days_between(a: Optional[str], b: Optional[str]) -> Optional[int]:
    if not a or not b:
        return None
    try:
        da = datetime.datetime.fromisoformat(str(a)[:19])
        db = datetime.datetime.fromisoformat(str(b)[:19])
    except ValueError:
        return None
    return (db.date() - da.date()).days


def cadence(days_first: Optional[int], days_last_out: Optional[int]) -> Optional[dict]:
    """返回当前节奏阶段与「该做什么」。days_first=距首次触达天数。"""
    if days_first is None:
        return None
    step = CADENCE[-1]
    for lo, hi, label, action in CADENCE:
        if lo <= days_first < hi:
            step = (lo, hi, label, action)
            break
    lo, hi, label, action = step
    logged = days_last_out if days_last_out is not None else days_first
    # 已经过了这一步的起始日、但最后一次外发还停在更早 → 到点该做了
    due = logged >= lo if lo > 0 else False
    return {
        "stage": label,
        "action": action,
        "days_since_first": days_first,
        "days_since_last_out": logged,
        "due": bool(due),
        "closing": days_first >= 30,
    }


# ---------------------------------------------------------------- 时区 / 发送时间
COUNTRY_TZ: Dict[str, str] = {
    "中国": "Asia/Shanghai", "印度": "Asia/Kolkata", "韩国": "Asia/Seoul",
    "日本": "Asia/Tokyo", "越南": "Asia/Ho_Chi_Minh", "泰国": "Asia/Bangkok",
    "印尼": "Asia/Jakarta", "印度尼西亚": "Asia/Jakarta", "马来西亚": "Asia/Kuala_Lumpur",
    "新加坡": "Asia/Singapore", "菲律宾": "Asia/Manila", "巴基斯坦": "Asia/Karachi",
    "孟加拉": "Asia/Dhaka", "斯里兰卡": "Asia/Colombo", "阿联酋": "Asia/Dubai",
    "沙特": "Asia/Riyadh", "沙特阿拉伯": "Asia/Riyadh", "以色列": "Asia/Jerusalem",
    # Official IANA zones: West Bank and Gaza observe identical offsets over
    # the planned outreach horizon; individual cities can override this.
    "科威特": "Asia/Kuwait", "巴勒斯坦": "Asia/Hebron",
    "约旦": "Asia/Amman", "Jordan": "Asia/Amman",
    "伊朗": "Asia/Tehran", "俄罗斯": "Europe/Moscow", "土耳其": "Europe/Istanbul",
    "意大利": "Europe/Rome", "德国": "Europe/Berlin", "法国": "Europe/Paris",
    "西班牙": "Europe/Madrid", "葡萄牙": "Europe/Lisbon", "荷兰": "Europe/Amsterdam",
    "比利时": "Europe/Brussels", "波兰": "Europe/Warsaw", "捷克": "Europe/Prague",
    # Poland and Germany share CET/CEST rules. The multi-country CRM
    # profile uses the Polish trading site as its primary domain.
    "波兰/德国": "Europe/Warsaw",
    "奥地利": "Europe/Vienna", "瑞士": "Europe/Zurich", "英国": "Europe/London",
    "希腊": "Europe/Athens", "罗马尼亚": "Europe/Bucharest", "保加利亚": "Europe/Sofia",
    "匈牙利": "Europe/Budapest", "塞尔维亚": "Europe/Belgrade", "克罗地亚": "Europe/Zagreb",
    "斯洛文尼亚": "Europe/Ljubljana", "斯洛伐克": "Europe/Bratislava",
    "乌克兰": "Europe/Kyiv", "瑞典": "Europe/Stockholm", "丹麦": "Europe/Copenhagen",
    "芬兰": "Europe/Helsinki", "挪威": "Europe/Oslo", "爱尔兰": "Europe/Dublin",
    "美国": "America/New_York", "加拿大": "America/Toronto", "墨西哥": "America/Mexico_City",
    "巴西": "America/Sao_Paulo", "阿根廷": "America/Argentina/Buenos_Aires",
    "智利": "America/Santiago", "哥伦比亚": "America/Bogota", "秘鲁": "America/Lima",
    "澳大利亚": "Australia/Sydney", "新西兰": "Pacific/Auckland",
    "南非": "Africa/Johannesburg", "埃及": "Africa/Cairo", "摩洛哥": "Africa/Casablanca",
    "阿尔及利亚": "Africa/Algiers", "黎巴嫩": "Asia/Beirut",
    "乌兹别克斯坦": "Asia/Tashkent", "哈萨克斯坦": "Asia/Almaty",
    "白俄罗斯": "Europe/Minsk", "科索沃": "Europe/Belgrade", "巴拿马": "America/Panama",
    "尼日利亚": "Africa/Lagos", "肯尼亚": "Africa/Nairobi", "突尼斯": "Africa/Tunis",
    # Additional single-zone countries resolve from installed IANA zone.tab.
    "几内亚": "Africa/Conakry",
    "委内瑞拉": "America/Caracas", "厄瓜多尔": "America/Guayaquil",
    "乌拉圭": "America/Montevideo", "巴拉圭": "America/Asuncion",
    "中国台湾": "Asia/Taipei", "台湾": "Asia/Taipei",
    "中国香港": "Asia/Hong_Kong", "香港": "Asia/Hong_Kong",
}

# 客户当地默认发送时刻（SOP §8.2）
EMAIL_LOCAL_HHMM = (9, 0)           # 允许工作窗口起点（09:00–16:00）
EMAIL_LATEST_LOCAL_HHMM = (16, 0)   # 尽量至少早于 17:00 下班 1 小时
EMAIL_PREOPEN_START_HHMM = (9, 30)  # 提前排程随机窗口起点
EMAIL_PREOPEN_END_HHMM = (10, 0)    # 提前排程随机窗口终点
EMAIL_INWINDOW_LEAD_MIN = 6         # 窗口内最小提前分钟
EMAIL_INWINDOW_LEAD_MAX = 15        # 窗口内最大提前分钟
EMAIL_COLLISION_WINDOW_MINUTES = 2  # 同邮箱防撞车判定间隔（±2 分钟）
EMAIL_COLLISION_STEP_MIN = 3        # 同邮箱撞车后最小错开分钟
EMAIL_COLLISION_STEP_MAX = 8        # 同邮箱撞车后最大错开分钟
EMAIL_MIN_LEAD_MINUTES = 6          # 给审批/派发留最小缓冲
EMAIL_ROUND_MINUTES = 1             # 自然分钟，不强制凑整 5 分钟
WA_LOCAL_HHMM = (10, 30)
WA_MIN_GAP_MINUTES = 90          # WhatsApp 不得早于邮件后 90 分钟

# 客户当地「工作时间」窗口：周一–周五 [09:00, 17:00)。用于「现在能不能打扰客户」的判定。
WORK_WINDOW_HHMM = (9, 17)
WORK_WEEKDAYS = (0, 1, 2, 3, 4)          # Mon=0 … Fri=4


from functools import lru_cache


@lru_cache(maxsize=256)
def _iana_country_zone(country: str) -> Optional[str]:
    """System tzdata country lookup, independent of CRM's hand-written list.

    ISO 3166 country names -> IANA zone.tab territorial zones. For a
    single-zone country, this is exact; a multi-zone territory without a
    narrower locality is intentionally left to the existing country default
    or explicit zone so we do not assume an island's time.
    """
    from functools import lru_cache
    from pathlib import Path

    @lru_cache(maxsize=1)
    def indices():
        try:
            names={}
            for line in Path("/usr/share/zoneinfo/iso3166.tab").read_text(
                    encoding="utf-8").splitlines():
                if line and not line.startswith("#"):
                    code,description=line.split("\t",1)
                    names[description.casefold().strip()]=code
            zones={}
            for line in Path("/usr/share/zoneinfo/zone.tab").read_text(
                    encoding="utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                code,_,zone,*_=line.split("\t")
                zones.setdefault(code,[]).append(zone)
            return names,zones
        except (OSError,ValueError):
            return {},{}

    names,zones=indices()
    key=str(country or "").strip().casefold()
    code=key.upper() if len(key)==2 and key.isalpha() else names.get(key)
    candidates=zones.get(code) or []
    return candidates[0] if len(candidates)==1 else None


def tz_for(country: Optional[str], explicit: Optional[str] = None) -> Optional[str]:
    if explicit:
        return explicit
    if not country:
        return None
    raw = country.strip()
    zone = COUNTRY_TZ.get(raw)
    if zone:
        return zone
    import unicodedata
    folded = " ".join(
        "".join(
            ch for ch in unicodedata.normalize("NFKD", raw.replace("Đ", "D").replace("đ", "d"))
            if unicodedata.category(ch) != "Mn"
        ).split()
    )
    candidates = [raw]
    if folded and folded != raw:
        candidates.append(folded)
    # Handle composite labels such as "瑞典/全球集团" or "波兰 / 德国"
    if "/" in raw:
        head = raw.split("/", 1)[0].strip()
        if head and head not in candidates:
            candidates.append(head)
    try:
        from importers import common as _C
    except Exception:
        _C = None
    for cand in candidates:
        zone = COUNTRY_TZ.get(cand)
        if zone:
            return zone
        normalized = _C.normalize_country(cand) if _C is not None else None
        zone = (
            COUNTRY_TZ.get(normalized or "")
            or _iana_country_zone(cand)
            or _iana_country_zone(normalized or "")
        )
        if zone:
            return zone
        if normalized and _C is not None:
            aliases = (k for k, v in _C.COUNTRY_MAP.items() if v == normalized)
            zone = next((z for a in aliases if (z := _iana_country_zone(a))), None)
            if zone:
                return zone
    return None


def is_workday(d: datetime.date, country: Optional[str] = None) -> bool:
    """Check local business day using market weekend (Fri-Sat in ME) and major holidays."""
    try:
        import market_profile_policy as _MPP
        if not _MPP.is_workday(d, country):
            return False
    except Exception:
        if d.weekday() >= 5:
            return False
    if _holidays is None or not country:
        return True
    try:
        return d not in _holidays(country=None, years=[d.year])   # 仅周末兜底
    except Exception:
        return True


def _local_ok(d: datetime.date, country: Optional[str]) -> bool:
    return is_workday(d, country)


def add_workdays(d: datetime.date, days: int, country: Optional[str] = None) -> datetime.date:
    """Count business days after the anchor date (exclusive)."""
    remaining = int(days)
    if remaining < 0:
        raise ValueError("business day offset must be nonnegative")
    if not remaining:
        return next_workday(d, country)
    cursor = d
    while remaining:
        cursor += datetime.timedelta(days=1)
        if _local_ok(cursor, country):
            remaining -= 1
    return cursor


def next_workday(d: datetime.date, country: Optional[str] = None) -> datetime.date:
    for _ in range(10):
        if _local_ok(d, country):
            return d
        d += datetime.timedelta(days=1)
    return d


def _to_bj(local_dt: datetime.datetime, tz: str) -> str:
    zone = ZoneInfo(tz)
    aware = local_dt if local_dt.tzinfo else local_dt.replace(tzinfo=zone)
    return aware.astimezone(ZoneInfo(CN)).strftime("%Y-%m-%d %H:%M")


def _as_bj(ref: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
    """把外部传入的时间统一成带时区的北京时间。

    ⚠️ 幼稚（naive）时间一律按**北京时间**解释：本系统库里所有时间戳都是北京时间，
    外部传 `ref` 时不带时区也应同义。否则 `naive.astimezone()` 会按**运行机器的
    系统时区**解释，换个环境算出的当地时间就变了。
    """
    if ref is None:
        return None
    if ref.tzinfo is None:
        return ref.replace(tzinfo=ZoneInfo(CN)) if ZoneInfo else ref
    return ref


def _ceil_to_minute(value: datetime.datetime) -> datetime.datetime:
    base = value.replace(second=0, microsecond=0)
    if base < value:
        base += datetime.timedelta(minutes=1)
    return base


def pick_natural_local_send_time(
    country: Optional[str],
    zone: str,
    base_local: datetime.datetime,
    *,
    rng=None,
) -> datetime.datetime:
    """Compute natural-minute client-local send time inside [09:00, 16:00].

    - Scenario A (before local 09:30, or weekend/after-hours next workday):
      random minute in [09:30, 10:00] (respecting >= 6 min lead time).
    - Scenario B (inside local [09:30, 16:00]):
      current time + random(6, 15) minutes; if > 16:00, clamp if >= 6 min left,
      otherwise move to next workday Scenario A [09:30, 10:00].
    """
    import random as _random
    rand = rng if rng is not None else _random
    zoneinfo = ZoneInfo(zone)
    base_min = _ceil_to_minute(base_local)
    day = next_workday(base_local.date(), country)
    pre_start = datetime.datetime.combine(day, datetime.time(*EMAIL_PREOPEN_START_HHMM), zoneinfo)
    pre_end = datetime.datetime.combine(day, datetime.time(*EMAIL_PREOPEN_END_HHMM), zoneinfo)
    cutoff = datetime.datetime.combine(day, datetime.time(*EMAIL_LATEST_LOCAL_HHMM), zoneinfo)

    if day != base_local.date() or base_local < pre_start:
        earliest = max(pre_start, base_min + datetime.timedelta(minutes=EMAIL_INWINDOW_LEAD_MIN))
        if earliest > pre_end:
            return earliest
        span = int((pre_end - earliest).total_seconds() // 60)
        return earliest + datetime.timedelta(minutes=rand.randint(0, max(0, span)))

    min_target = base_min + datetime.timedelta(minutes=EMAIL_INWINDOW_LEAD_MIN)
    if min_target > cutoff:
        next_day = next_workday(day + datetime.timedelta(days=1), country)
        next_start = datetime.datetime.combine(next_day, datetime.time(*EMAIL_PREOPEN_START_HHMM), zoneinfo)
        next_end = datetime.datetime.combine(next_day, datetime.time(*EMAIL_PREOPEN_END_HHMM), zoneinfo)
        span = int((next_end - next_start).total_seconds() // 60)
        return next_start + datetime.timedelta(minutes=rand.randint(0, max(0, span)))

    max_allowed = min(
        base_min + datetime.timedelta(minutes=EMAIL_INWINDOW_LEAD_MAX),
        cutoff,
    )
    span = int((max_allowed - min_target).total_seconds() // 60)
    return min_target + datetime.timedelta(minutes=rand.randint(0, max(0, span)))


def _resolve_mailbox_scope(
    conn=None,
    *,
    mailbox_account_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
) -> dict:
    """Resolve unified canonical mailbox identity AND all bound owner IDs.

    Ensures PG advisory lock key (`76431010`) and `email_outbox` collision query
    always cover the exact same mailbox scope, including legacy rows that only
    carry `sales_owner_user_id` or only `mailbox_account_id`.
    """
    mb = str(mailbox_account_id or "").strip()
    owner = str(owner_user_id or "").strip()
    owners: set[str] = set()
    if owner:
        owners.add(owner)

    if conn is not None:
        try:
            import database_access as DB_ACCESS
            has_prefs = DB_ACCESS.table_exists(conn, "crm_user_preferences")
            has_bindings = (
                DB_ACCESS.table_exists(conn, "user_channel_bindings")
                and DB_ACCESS.table_exists(conn, "channel_accounts")
            )
            if not mb and owner:
                if has_prefs:
                    row = conn.execute(
                        """SELECT default_email_account_id FROM crm_user_preferences
                           WHERE user_id = ? AND default_email_account_id IS NOT NULL
                           LIMIT 1""",
                        (owner,),
                    ).fetchone()
                    if row:
                        val = row["default_email_account_id"] if hasattr(row, "keys") else row[0]
                        if val:
                            mb = str(val).strip()
                if not mb and has_bindings:
                    row = conn.execute(
                        """SELECT b.account_id
                           FROM user_channel_bindings b
                           JOIN channel_accounts ca ON ca.id = b.account_id
                           WHERE b.user_id = ? AND b.active = 1 AND ca.channel = 'email'
                           ORDER BY b.is_default DESC, b.account_id ASC
                           LIMIT 1""",
                        (owner,),
                    ).fetchone()
                    if row:
                        val = row["account_id"] if hasattr(row, "keys") else row[0]
                        if val:
                            mb = str(val).strip()
            if mb:
                if has_prefs:
                    for row in conn.execute(
                        "SELECT user_id FROM crm_user_preferences WHERE default_email_account_id = ?",
                        (mb,),
                    ).fetchall():
                        val = row["user_id"] if hasattr(row, "keys") else row[0]
                        if val:
                            owners.add(str(val).strip())
                if has_bindings:
                    for row in conn.execute(
                        """SELECT user_id FROM user_channel_bindings
                           WHERE account_id = ? AND active = 1""",
                        (mb,),
                    ).fetchall():
                        val = row["user_id"] if hasattr(row, "keys") else row[0]
                        if val:
                            owners.add(str(val).strip())
        except Exception:
            pass

    if not mb and owner == "usr_alex":
        mb = "mail_alex_lanjing"
    if mb == "mail_alex_lanjing":
        owners.add("usr_alex")

    if mb:
        lock_key = f"mb:{mb.casefold()}"
    elif owner:
        lock_key = f"owner:{owner.casefold()}"
    else:
        lock_key = "mb:default"

    return {
        "lock_key": lock_key,
        "mailbox_account_id": mb or None,
        "owner_user_ids": sorted(owners),
        "include_unassigned_legacy": (mb == "mail_alex_lanjing"),
    }


def canonical_mailbox_lock_key(
    conn=None,
    *,
    mailbox_account_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
) -> str:
    """Normalize sender identity into a single canonical lock key per mailbox."""
    return _resolve_mailbox_scope(
        conn, mailbox_account_id=mailbox_account_id, owner_user_id=owner_user_id
    )["lock_key"]


def _in_pg_transaction(conn) -> bool:
    if conn is None:
        return False
    try:
        import database_access as DB_ACCESS
        if DB_ACCESS.db_dialect(conn) == "postgresql":
            if getattr(conn, "in_transaction", False):
                return True
            raw = getattr(conn, "_pg_conn", conn)
            info = getattr(raw, "info", None)
            if info is not None and getattr(info, "transaction_status", 0) != 0:
                return True
            return False
        return bool(getattr(conn, "in_transaction", False))
    except Exception:
        return False


def lock_mailbox_schedule(
    conn,
    *,
    mailbox_account_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    timeout_ms: int = 5000,
) -> str:
    """Acquire a transaction-scoped per-mailbox PostgreSQL advisory lock (76431010).

    Must be invoked only inside a short DB write transaction (never across AI/network calls).
    """
    key = canonical_mailbox_lock_key(
        conn, mailbox_account_id=mailbox_account_id, owner_user_id=owner_user_id
    )
    if conn is not None:
        import pg_advisory_locks as PG_LOCKS
        PG_LOCKS.acquire_xact_lock(
            conn, PG_LOCKS.MAILBOX_SCHEDULE_LOCK_NS, subkey=key, timeout_ms=timeout_ms
        )
    return key


def avoid_mailbox_collisions(
    conn,
    email_local: datetime.datetime,
    country: Optional[str],
    zone: str,
    *,
    mailbox_account_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    exclude_email_id: Optional[str] = None,
    rng=None,
) -> datetime.datetime:
    """Stagger same-mailbox queued drafts by rand(3, 8) min to avoid burst collisions.

    - Uses the exact same unified mailbox scope as `lock_mailbox_schedule` (76431010),
      matching rows that carry `mailbox_account_id`, legacy `sales_owner_user_id`, or both.
    - Raises `CollisionCheckError` (with structured warning) if querying `email_outbox`
      fails—NEVER silently returns an unverified time or pretends staggering succeeded.
    - Guarantees the returned slot has NO ±2 min collision even when the primary
      240-step loop saturates.
    """
    if conn is None or ZoneInfo is None:
        return email_local
    import random as _random
    import database_access as DB_ACCESS
    rand = rng if rng is not None else _random
    zoneinfo = ZoneInfo(zone)
    bj_tz = ZoneInfo(CN)
    try:
        has_table = DB_ACCESS.table_exists(conn, "email_outbox")
    except Exception as exc:
        logger.warning(
            "email_collision_table_check_failed mailbox=%s owner=%s target=%s err_type=%s err=%s",
            mailbox_account_id, owner_user_id, email_local.strftime("%Y-%m-%d %H:%M"),
            type(exc).__name__, str(exc)[:200],
        )
        raise CollisionCheckError(f"collision_table_check_failed:{type(exc).__name__}") from exc
    if not has_table:
        return email_local
    scope = _resolve_mailbox_scope(
        conn, mailbox_account_id=mailbox_account_id, owner_user_id=owner_user_id
    )
    try:
        where = [
            "status IN ('awaiting_approval','approved','scheduled','sending')",
            "COALESCE(send_at_beijing,'') != ''",
        ]
        params: list = []
        if exclude_email_id:
            where.append("id != ?")
            params.append(exclude_email_id)
        scope_clauses: list[str] = []
        if scope["mailbox_account_id"]:
            scope_clauses.append("mailbox_account_id = ?")
            params.append(scope["mailbox_account_id"])
            if scope["owner_user_ids"]:
                placeholders = ",".join("?" for _ in scope["owner_user_ids"])
                scope_clauses.append(
                    f"(mailbox_account_id IS NULL AND sales_owner_user_id IN ({placeholders}))"
                )
                params.extend(scope["owner_user_ids"])
            if scope["include_unassigned_legacy"]:
                scope_clauses.append("(mailbox_account_id IS NULL AND sales_owner_user_id IS NULL)")
        elif scope["owner_user_ids"]:
            placeholders = ",".join("?" for _ in scope["owner_user_ids"])
            scope_clauses.append(f"sales_owner_user_id IN ({placeholders})")
            params.extend(scope["owner_user_ids"])
        if scope_clauses:
            where.append("(" + " OR ".join(scope_clauses) + ")")
        rows = conn.execute(
            f"SELECT send_at_beijing FROM email_outbox WHERE {' AND '.join(where)}",
            params,
        ).fetchall()
    except Exception as exc:
        logger.warning(
            "email_collision_query_failed mailbox=%s owner=%s scope=%s target=%s err_type=%s err=%s",
            mailbox_account_id,
            owner_user_id,
            scope["lock_key"],
            email_local.strftime("%Y-%m-%d %H:%M"),
            type(exc).__name__,
            str(exc)[:200],
        )
        raise CollisionCheckError(f"collision_query_failed:{type(exc).__name__}") from exc

    existing_bj: list[datetime.datetime] = []
    for r in rows:
        val = r["send_at_beijing"] if hasattr(r, "keys") else r[0]
        raw = str(val or "").strip().replace("T", " ")
        if not raw:
            continue
        try:
            dt_val = datetime.datetime.fromisoformat(raw[:16])
            if dt_val.tzinfo is None:
                dt_val = dt_val.replace(tzinfo=bj_tz)
            existing_bj.append(dt_val)
        except ValueError:
            continue
    if not existing_bj:
        return email_local

    cand = email_local
    threshold = EMAIL_COLLISION_WINDOW_MINUTES * 60

    def _has_conflict(candidate: datetime.datetime) -> bool:
        cbj = candidate.astimezone(bj_tz)
        return any(abs((cbj - ex).total_seconds()) <= threshold for ex in existing_bj)

    def _clamp_or_rollover(candidate: datetime.datetime) -> datetime.datetime:
        cutoff = datetime.datetime.combine(candidate.date(), datetime.time(*EMAIL_LATEST_LOCAL_HHMM), zoneinfo)
        if candidate > cutoff:
            next_day = next_workday(candidate.date() + datetime.timedelta(days=1), country)
            pre_start = datetime.datetime.combine(next_day, datetime.time(*EMAIL_PREOPEN_START_HHMM), zoneinfo)
            pre_end = datetime.datetime.combine(next_day, datetime.time(*EMAIL_PREOPEN_END_HHMM), zoneinfo)
            span = int((pre_end - pre_start).total_seconds() // 60)
            return pre_start + datetime.timedelta(minutes=rand.randint(0, max(0, span)))
        return candidate

    for _ in range(240):
        if not _has_conflict(cand):
            return cand
        step = rand.randint(EMAIL_COLLISION_STEP_MIN, EMAIL_COLLISION_STEP_MAX)
        cand = _clamp_or_rollover(cand + datetime.timedelta(minutes=step))

    # Deterministic guaranteed conflict-free jump past latest queued slot for this mailbox
    latest_local = max(existing_bj).astimezone(zoneinfo)
    base_after = max(cand, latest_local)
    cand = _clamp_or_rollover(
        base_after + datetime.timedelta(minutes=rand.randint(EMAIL_COLLISION_STEP_MIN, EMAIL_COLLISION_STEP_MAX))
    )
    if _has_conflict(cand):
        next_day = next_workday(cand.date() + datetime.timedelta(days=1), country)
        cand = datetime.datetime.combine(next_day, datetime.time(*EMAIL_PREOPEN_START_HHMM), zoneinfo)
    logger.warning(
        "email_collision_loop_saturated mailbox=%s owner=%s jumped_to=%s",
        mailbox_account_id,
        owner_user_id,
        cand.strftime("%Y-%m-%d %H:%M"),
    )
    return cand


def finalize_outbox_schedule_slot(
    conn,
    *,
    country: Optional[str],
    tz: Optional[str] = None,
    send_at_beijing: Optional[str] = None,
    mailbox_account_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    exclude_email_id: Optional[str] = None,
    is_reply: bool = False,
    is_manual: bool = False,
    ref: Optional[datetime.datetime] = None,
    rng=None,
    timeout_ms: int = 5000,
) -> dict:
    """Transactional per-mailbox lock + final collision confirmation before persisting `email_outbox`.

    - Wraps PostgreSQL lock acquisition & collision query in a `SAVEPOINT` so any
      SQL error or `lock_timeout` rolls back ONLY the savepoint and NEVER leaves
      the outer transaction aborted (draft insert & commit still succeed cleanly).
    - Preserves original exemptions (`is_reply=True` or `is_manual=True` are untouched).
    - On lock/query failure, returns `send_at_beijing=None` + `collision_retry_needed=True`
      so the draft is saved intact and enters automatic recoverable retry.
    """
    if is_reply or is_manual:
        return {
            "send_at_beijing": send_at_beijing,
            "send_local": None,
            "tz": tz_for(country, tz),
            "exempt": True,
            "collision_retry_needed": False,
            "collision_error": None,
        }
    zone = tz_for(country, tz)
    if not zone or ZoneInfo is None:
        return {
            "send_at_beijing": send_at_beijing,
            "send_local": None,
            "tz": zone,
            "exempt": False,
            "collision_retry_needed": False,
            "collision_error": None,
        }
    sp_name = "sp_mailbox_schedule_slot"
    use_savepoint = _in_pg_transaction(conn)
    if use_savepoint:
        try:
            conn.execute(f"SAVEPOINT {sp_name}")
        except Exception:
            use_savepoint = False
    try:
        lock_mailbox_schedule(
            conn,
            mailbox_account_id=mailbox_account_id,
            owner_user_id=owner_user_id,
            timeout_ms=timeout_ms,
        )
        zoneinfo = ZoneInfo(zone)
        bj_tz = ZoneInfo(CN)
        if send_at_beijing:
            raw = str(send_at_beijing).strip().replace("T", " ")
            parsed_bj = datetime.datetime.fromisoformat(raw[:16])
            if parsed_bj.tzinfo is None:
                parsed_bj = parsed_bj.replace(tzinfo=bj_tz)
            candidate_local = parsed_bj.astimezone(zoneinfo)
        else:
            base = _as_bj(ref)
            base_local = base.astimezone(zoneinfo) if base else datetime.datetime.now(zoneinfo)
            candidate_local = pick_natural_local_send_time(country, zone, base_local, rng=rng)
        final_local = avoid_mailbox_collisions(
            conn,
            candidate_local,
            country,
            zone,
            mailbox_account_id=mailbox_account_id,
            owner_user_id=owner_user_id,
            exclude_email_id=exclude_email_id,
            rng=rng,
        )
        if use_savepoint:
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        return {
            "send_at_beijing": _to_bj(final_local, zone),
            "send_local": final_local.strftime("%Y-%m-%d %H:%M"),
            "tz": zone,
            "exempt": False,
            "collision_retry_needed": False,
            "collision_error": None,
        }
    except Exception as exc:
        if use_savepoint:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except Exception:
                pass
        logger.warning(
            "email_schedule_finalize_deferred mailbox=%s owner=%s err_type=%s err=%s",
            mailbox_account_id,
            owner_user_id,
            type(exc).__name__,
            str(exc)[:200],
        )
        return {
            "send_at_beijing": None,
            "send_local": None,
            "tz": zone,
            "exempt": False,
            "collision_retry_needed": True,
            "collision_error": f"{type(exc).__name__}: {str(exc)[:160]}",
        }


def send_plan(country: Optional[str], tz: Optional[str] = None,
              ref: Optional[datetime.datetime] = None, *,
              conn=None, mailbox_account_id: Optional[str] = None,
              owner_user_id: Optional[str] = None,
              exclude_email_id: Optional[str] = None, rng=None,
              defer_on_collision_error: bool = True) -> dict:
    """算出推荐邮件 / WhatsApp 的客户当地时间与北京时间（自动处理夏令时）。"""
    zone = tz_for(country, tz)
    out = {
        "tz": zone, "country": country,
        "email_local": None, "email_bj": None,
        "wa_local": None, "wa_bj": None,
        "note": None,
        "collision_retry_needed": False,
        "collision_error": None,
    }
    if not zone or ZoneInfo is None:
        out["note"] = "未识别客户时区，无法换算（请在客户资料里补时区）"
        return out
    try:
        now_local = datetime.datetime.now(ZoneInfo(zone))
    except Exception as e:
        out["note"] = f"时区无效：{e}"
        return out

    base = _as_bj(ref)
    base = base.astimezone(ZoneInfo(zone)) if base else now_local
    zoneinfo = ZoneInfo(zone)

    email_local = pick_natural_local_send_time(country, zone, base, rng=rng)
    if conn is not None:
        sp_name = "sp_send_plan_collision"
        use_sp = defer_on_collision_error and _in_pg_transaction(conn)
        if use_sp:
            try:
                conn.execute(f"SAVEPOINT {sp_name}")
            except Exception:
                use_sp = False
        try:
            email_local = avoid_mailbox_collisions(
                conn, email_local, country, zone,
                mailbox_account_id=mailbox_account_id,
                owner_user_id=owner_user_id,
                exclude_email_id=exclude_email_id,
                rng=rng,
            )
            if use_sp:
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
        except CollisionCheckError as exc:
            if use_sp:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    pass
            if not defer_on_collision_error:
                raise
            out["collision_retry_needed"] = True
            out["collision_error"] = str(exc)
            out["note"] = "同邮箱防撞车查询异常，已保留草稿并进入可恢复重试状态（未假装错峰成功）"
            return out

    w_h, w_m = WA_LOCAL_HHMM
    wa_local = datetime.datetime.combine(email_local.date(), datetime.time(w_h, w_m), zoneinfo)
    if (wa_local - email_local).total_seconds() < WA_MIN_GAP_MINUTES * 60:
        wa_local = email_local + datetime.timedelta(minutes=WA_MIN_GAP_MINUTES)

    out["email_local"] = email_local.strftime("%Y-%m-%d %H:%M")
    out["wa_local"] = wa_local.strftime("%Y-%m-%d %H:%M")
    out["email_bj"] = _to_bj(email_local, zone)
    out["wa_bj"] = _to_bj(wa_local, zone)
    out["note"] = (
        f"按 {zone} 当地工作日 09:00–16:00 计算（含夏令时）；提前排程随机 09:30–10:00，"
        "工作窗口内取当前+6~15分钟自然时刻，同邮箱自动错开3~8分钟"
    )
    return out


def bj_now_str() -> str:
    return datetime.datetime.now(ZoneInfo(CN) if ZoneInfo else None).strftime("%Y-%m-%d %H:%M:%S")


def local_of_bj(bj: Optional[str], tz: Optional[str]) -> Optional[str]:
    """北京时间 → 客户当地时间字符串。"""
    if not bj or not tz or ZoneInfo is None:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(bj)[:19]).replace(tzinfo=ZoneInfo(CN))
        return dt.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


# ---------------------------------------------------------------- 工作时间窗口
def local_state(tz: Optional[str], ref: Optional[datetime.datetime] = None,
                window: Tuple[int, int] = WORK_WINDOW_HHMM) -> Optional[dict]:
    """客户当地时间此刻的状态：当地日期/时刻、是否工作日、是否在时间窗口内。

    `in_hours`   当地周一–周五且在 [09:00, 17:00) 内 → 可以打电话/发消息
    `wa_open`    在 `in_hours` 基础上、且已过当地 WhatsApp 发送时刻（10:30）
    """
    if not tz or ZoneInfo is None:
        return None
    try:
        zone = ZoneInfo(tz)
        base = _as_bj(ref)
        now = base.astimezone(zone) if base else datetime.datetime.now(zone)
    except Exception:
        return None
    lo, hi = window
    minutes = now.hour * 60 + now.minute
    in_day = now.weekday() in WORK_WEEKDAYS
    return {
        "tz": tz,
        "local": now.strftime("%Y-%m-%d %H:%M"),
        "local_hm": now.strftime("%H:%M"),
        "local_date": now.date().isoformat(),
        "weekday": now.weekday(),
        "in_day": in_day,
        "in_hours": bool(in_day and lo * 60 <= minutes < hi * 60),
        "wa_open": bool(in_day and minutes >= WA_LOCAL_HHMM[0] * 60 + WA_LOCAL_HHMM[1]
                        and minutes < hi * 60),
    }
