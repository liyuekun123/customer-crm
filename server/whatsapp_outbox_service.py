"""WhatsApp outbox approval/hash helpers."""
from __future__ import annotations

import datetime
import hashlib
import json
import re
from zoneinfo import ZoneInfo

BJ = ZoneInfo("Asia/Shanghai")
_HASH_FIELDS = ("recipient_name", "phone_e164", "message", "send_at_beijing", "mode")


def normalize_phone(value: str | None) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if not 7 <= len(digits) <= 15:
        raise ValueError("WhatsApp 号码必须为包含国家代码的 7–15 位国际号码")
    return digits


def normalize_mode(value: str | None) -> str:
    return "confirm_before_send" if value == "confirm_before_send" else "auto_send"


def validate_send_at(value: str | None, *, now: datetime.datetime | None = None) -> str:
    raw = str(value or "").strip()
    try:
        dt = datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=BJ)
    except ValueError as exc:
        raise ValueError("发送时间必须为北京时间 YYYY-MM-DD HH:MM") from exc
    current = now or datetime.datetime.now(BJ)
    if dt.timestamp() < current.timestamp() + 5:
        raise ValueError("发送时间必须至少晚于当前时间 5 秒")
    return raw


def scheduled_at_ms(value: str) -> int:
    dt = datetime.datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=BJ)
    return int(dt.timestamp() * 1000)


def content_hash(row: dict) -> str:
    payload = {
        "recipient_name": str(row.get("recipient_name") or "").strip(),
        "phone_e164": normalize_phone(row.get("phone_e164")),
        "message": str(row.get("message") or "").strip(),
        "send_at_beijing": str(row.get("send_at_beijing") or "").strip(),
        "mode": normalize_mode(row.get("mode")),
    }
    # Multi-user approval binds the sending WA identity; old rows without
    # wa_account_id keep their original content hash and approved status.
    if row.get("wa_account_id"):
        payload.update({
            "wa_account_id": row["wa_account_id"],
            "sales_owner_user_id": row.get("sales_owner_user_id") or "",
            "sender_identity_hash": row.get("sender_identity_hash") or "",
        })
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def approval_valid(row: dict) -> bool:
    approved = str(row.get("approved_content_hash") or "")
    current = str(row.get("content_hash") or "")
    return (
        row.get("approval_status") == "approved"
        and bool(approved)
        and current == approved
        and content_hash(row) == current
    )


def validate_payload(row: dict, *, check_future: bool = True) -> dict:
    clean = dict(row)
    clean["recipient_name"] = str(clean.get("recipient_name") or "").strip()
    if not clean["recipient_name"]:
        raise ValueError("WhatsApp 收件人显示名称不能为空")
    clean["phone_e164"] = normalize_phone(clean.get("phone_e164"))
    clean["message"] = str(clean.get("message") or "").strip()
    if not clean["message"] or len(clean["message"]) > 4096:
        raise ValueError("WhatsApp 消息必须为 1–4096 个字符")
    clean["mode"] = normalize_mode(clean.get("mode"))
    if check_future:
        clean["send_at_beijing"] = validate_send_at(clean.get("send_at_beijing"))
    else:
        raw = str(clean.get("send_at_beijing") or "").strip()
        datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M")
        clean["send_at_beijing"] = raw
    clean["content_hash"] = content_hash(clean)
    return clean
