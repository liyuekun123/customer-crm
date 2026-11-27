"""Company-aware, READ-ONLY access to historical Luoke customer evidence.

This module never writes to the legacy database, imports its tasks as active
tasks, or presents Luoke communications as Lanjing communications. The archive
must be a previous snapshot, never the live production source.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote as urlquote

CRM_ROOT = Path(__file__).resolve().parents[1]
_LIVE_LUOKE_PATH = (CRM_ROOT / "server/data/luoke_crm.db").resolve()
_MAX_CONTACTS = 40
_MAX_EVENTS = 35
_MAX_EMAILS = 15
_MAX_QUOTES = 15


class LegacyKnowledgeError(RuntimeError):
    pass


def archive_path(path: str | Path | None = None) -> tuple[Path, str]:
    """Select explicit archived DB or latest *pre-freeze* baseline as fallback."""
    specified = str(path or os.environ.get("CRM_LUOKE_HISTORY_DB") or "").strip()
    if specified:
        candidate = Path(specified).expanduser().resolve()
        source_type = "archive" if "prearchive" not in str(candidate) else "prefreeze_baseline"
    else:
        final = CRM_ROOT / "backups/luoke_archive/luoke_crm.db"
        if final.is_file():
            candidate, source_type = final.resolve(), "immutable_archive"
        else:
            copies = sorted(
                (CRM_ROOT / "backups").glob("fz00_luoke_prearchive_*/luoke_crm.db"),
                key=lambda p: p.parent.name,
                reverse=True,
            )
            if copies:
                candidate, source_type = copies[0].resolve(), "prefreeze_baseline"
            else:
                # The 2026-10-19 Luoke archive file was removed. Recover
                # read-only access only from this explicitly verified 2026-10-05
                # Luoke-era snapshot; never from a modern 'luoke_crm' backup
                # that may actually contain the Lanjing customer-ID namespace.
                recovery = CRM_ROOT / "server/data/luoke_crm.before_ds04_source_pilot_20261005.db"
                if not recovery.is_file():
                    raise LegacyKnowledgeError("洛可封存快照缺失，且无可验证的早期只读备份")
                candidate, source_type = recovery.resolve(), "recovery_snapshot_20261005_incomplete"
    if candidate == _LIVE_LUOKE_PATH:
        raise LegacyKnowledgeError("禁止从正在运行的洛可 CRM 生产库进行澜晶历史查询")
    if not candidate.is_file():
        raise LegacyKnowledgeError("洛可历史只读归档不可访问")
    if candidate.suffix != ".db":
        raise LegacyKnowledgeError("洛可历史只接受独立 SQLite 归档")
    return candidate, source_type


def _connect_archive(path: Path) -> sqlite3.Connection:
    # URI enforces no writes (and avoids creating a missing file).
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _str(value: Any, *, limit: int = 900) -> str:
    return str(value or "").strip()[:limit]


def _normalized_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _normalized_domain(value: str) -> str:
    value = str(value or "").strip().lower()
    value = re.sub(r"^https?://", "", value)
    value = value.removeprefix("www.").split("/", 1)[0]
    return value.split(":", 1)[0].strip(".")


def _summarize_customer(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    return {
        "legacy_customer_id": item.get("id"),
        "name": item.get("name"),
        "domain": item.get("domain"),
        "country": item.get("country"),
        "customer_type": item.get("customer_type"),
        "legacy_status_only": item.get("status"),
        "legacy_priority_only": item.get("priority"),
        "legacy_last_touch_at": item.get("last_touch_at"),
        "excluded": bool(item.get("excluded")),
        "exclude_reason": _str(item.get("exclude_reason"), limit=450),
    }


def search_customer(query: str, *, path: str | Path | None = None,
                    limit: int = 12) -> dict[str, Any]:
    """Search company ID, domain or exact normalized company name.

    Broad LIKE is discovery-only: client must resolve ambiguous identity before
    importing any preference/contact evidence into a Lanjing development plan.
    """
    raw = _str(query, limit=300)
    if not raw:
        raise LegacyKnowledgeError("客户检索条件不能为空")
    selected, source_type = archive_path(path)
    limit = max(1, min(limit, 25))
    normalized = _normalized_name(raw)
    domain = _normalized_domain(raw)
    with _connect_archive(selected) as conn:
        rows = conn.execute(
            "SELECT id,name,norm_name,domain,aliases,country,customer_type,"
            " status,priority,last_touch_at,excluded,exclude_reason"
            " FROM customers ORDER BY name"
        ).fetchall()
    candidates: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        item = dict(row)
        known_domain = _normalized_domain(item.get("domain") or "")
        name = _normalized_name(str(item.get("name") or ""))
        norm_name = _normalized_name(str(item.get("norm_name") or ""))
        aliases = _str(item.get("aliases"), limit=4000)
        if raw.upper() == str(item.get("id") or "").upper():
            rank = 0
        elif domain and known_domain and domain == known_domain:
            rank = 1
        elif normalized and normalized in {name, norm_name}:
            rank = 2
        elif normalized and any(normalized == _normalized_name(a)
                                for a in re.split(r"[,;|\n，；]+", aliases) if a.strip()):
            rank = 3
        elif len(normalized) >= 5 and (
            normalized in name or normalized in norm_name
        ):
            rank = 4
        else:
            continue
        candidates.append((rank, _summarize_customer(row)))
    candidates.sort(key=lambda item: (item[0], str(item[1]["name"])))
    matches = [x[1] for x in candidates[:limit]]
    if not matches:
        confidence = "none"
    elif len(candidates) == 1 and candidates[0][0] <= 3:
        confidence = "verified_match_candidate"
    else:
        confidence = "ambiguous_check_identity"
    return {
        "historical_source": "LUOKE",
        "archive_type": source_type,
        "historical_database_readonly": True,
        "query": raw,
        "match_confidence": confidence,
        "matches": matches,
        "total_matches": len(candidates),
        "policy": "查找结果不是澜晶客户阶段或已发送证据；如多主体冲突先核验官网域名。",
    }


def history_by_id(customer_id: str, *, path: str | Path | None = None,
                  events_limit: int = _MAX_EVENTS) -> dict[str, Any]:
    selected, source_type = archive_path(path)
    if not re.fullmatch(r"CUS-[0-9]+", str(customer_id or "")):
        raise LegacyKnowledgeError("需要准确的洛可历史 CUS 客户 ID")
    events_limit = max(1, min(events_limit, 100))
    with _connect_archive(selected) as conn:
        customer = conn.execute(
            "SELECT * FROM customers WHERE id=?", (customer_id,)
        ).fetchone()
        if customer is None:
            raise LegacyKnowledgeError("洛可历史客户 ID 不存在")
        c = dict(customer)
        contacts = [dict(x) for x in conn.execute(
            "SELECT id,name,role,role_class,email,phone,whatsapp,source,"
            " verified_at,email_status,verify_result,verify_note,is_do_not_send"
            " FROM contacts WHERE customer_id=? ORDER BY is_primary DESC,id"
            " LIMIT ?", (customer_id, _MAX_CONTACTS)
        )]
        events = [dict(x) for x in conn.execute(
            "SELECT id,channel,direction,event_type,occurred_at_bj,subject,"
            " summary,outcome,related_products,source,body,message_id"
            " FROM events WHERE customer_id=? ORDER BY occurred_at_bj DESC,id DESC"
            " LIMIT ?", (customer_id, events_limit)
        )]
        outbound = [dict(x) for x in conn.execute(
            "SELECT id,to_addr,cc,subject,body_text,send_at_beijing,sent_at,"
            " status,smtp_status,archive_status,smtp_message_id"
            " FROM email_outbox WHERE customer_id=? AND status IN"
            " ('sent','sent_archive_failed') ORDER BY sent_at DESC,id DESC"
            " LIMIT ?", (customer_id, _MAX_EMAILS)
        )]
        inbound = [dict(x) for x in conn.execute(
            "SELECT id,from_addr,from_name,subject,body_text,received_at_bj,kind,"
            " match_status,message_id FROM email_inbound"
            " WHERE customer_id=? ORDER BY received_at_bj DESC,id DESC"
            " LIMIT ?", (customer_id, _MAX_EMAILS)
        )]
        quotes = [dict(x) for x in conn.execute(
            "SELECT id,product_code,product_name,price,currency,unit,qty,moq,"
            " incoterm,destination,valid_until,created_at"
            " FROM quotes WHERE customer_id=? ORDER BY created_at DESC,id DESC"
            " LIMIT ?", (customer_id, _MAX_QUOTES)
        )]
    suppression = {
        "legacy_customer_excluded": bool(c.get("excluded")),
        "legacy_customer_exclusion_reason": _str(c.get("exclude_reason"),limit=800),
        "legacy_customer_status": c.get("status"),
        "blocked_contacts": [
            {"legacy_contact_id": x.get("id"), "email": x.get("email"),
             "verify_result": x.get("verify_result"),
             "is_do_not_send": bool(x.get("is_do_not_send"))}
            for x in contacts if x.get("is_do_not_send")
            or str(x.get("verify_result") or "") in {"退信","无MX","语法非法","封禁"}
        ],
    }
    if c.get("excluded") or str(c.get("status") or "") in {
        "不再开发", "无效联系人"
    }:
        disposition = "needs_legal_and_do_not_contact_review"
    elif suppression["blocked_contacts"]:
        disposition = "reverify_contact_and_do_not_send_blocked_addresses"
    else:
        disposition = "historical_preference_only_not_contact_authorization"
    return {
        "historical_source": "LUOKE",
        "archive_type": source_type,
        "historical_database_readonly": True,
        "legacy_customer_id": customer_id,
        "customer_identity": {
            "name": c.get("name"), "aliases": _str(c.get("aliases"), limit=600),
            "domain": c.get("domain"), "country": c.get("country"),
            "customer_type": c.get("customer_type"),
            "last_verified_company_profile": _str(c.get("profile_md"),limit=120000),
            "legacy_notes": _str(c.get("notes"),limit=1800),
        },
        "legacy_business_status_only": {
            "status": c.get("status"), "first_touch_at": c.get("first_touch_at"),
            "last_touch_at": c.get("last_touch_at"),
            "priority": c.get("priority"), "score": c.get("score"),
        },
        "contact_evidence": [
            {"legacy_contact_id": x.get("id"),
             "name": x.get("name"), "role": x.get("role"),
             "role_class": x.get("role_class"), "email": x.get("email"),
             "phone": x.get("phone"), "whatsapp": x.get("whatsapp"),
             "last_verified_at": x.get("verified_at"),
             "source": x.get("source"),
             "verification": x.get("verify_result"),
             "do_not_send": bool(x.get("is_do_not_send"))}
            for x in contacts
        ],
        "recent_legacy_events": [
            {"legacy_event_id": x["id"],
             "channel": x.get("channel"), "direction": x.get("direction"),
             "occurred_at": x.get("occurred_at_bj"),
             "subject": _str(x.get("subject"),limit=240),
             "summary": _str(x.get("summary"),limit=1100),
             "outcome": _str(x.get("outcome"),limit=600),
             "related_products": _str(x.get("related_products"),limit=600),
             "source": _str(x.get("source"),limit=140),
             "body_excerpt": _str(x.get("body"),limit=1600),
             "message_id": x.get("message_id")}
            for x in events
        ],
        "legacy_actual_outbound_email_only": [
            {"legacy_outbox_id": x["id"],"to":x.get("to_addr"),
             "subject":_str(x.get("subject"),limit=240),
             "body_excerpt":_str(x.get("body_text"),limit=1900),
             "sent_at":x.get("sent_at"),
             "smtp_message_id":x.get("smtp_message_id"),
             "smtp_status":x.get("smtp_status")}
            for x in outbound if x.get("sent_at")
        ],
        "legacy_inbound_customer_email": [
            {"legacy_inbound_id": x["id"], "from":x.get("from_addr"),
             "subject":_str(x.get("subject"),limit=240),
             "body_excerpt":_str(x.get("body_text"),limit=1500),
             "received_at":x.get("received_at_bj"), "kind":x.get("kind")}
            for x in inbound
        ],
        "legacy_quote_reference_only": quotes,
        "contact_suppression": suppression,
        "lanjing_contact_eligibility": disposition,
        "lanjing_first_touch_status": "not_contacted",
        "allowed_usage": [
            "用于推断澜晶首封开发信的适配产品、语言、沟通渠道、发送时机",
            "可以供内部销售检查旧需求、报价、样品，但旧进度不计入澜晶业绩",
            "对外必须介绍 Qingdao Lanjing Chemical 为新的供应商",
            "不得以洛可发件或收到的回复代替澜晶首次联系",
            "明确禁发/退订/退信必须先阻断并人工复核",
        ],
    }


# Explicitly whitelisted historical fields. All SQL is against a frozen or
# dated recovery snapshot opened with mode=ro + query_only=ON.
_FULL_HISTORY_FIELDS = {
    "contacts": ("id", "name", "role", "role_class", "level", "email", "phone",
                 "whatsapp", "email_status", "verify_result", "verify_note",
                 "is_do_not_send", "source", "verified_at", "notes"),
    "events": ("id", "channel", "direction", "event_type", "occurred_at_bj",
               "occurred_at_local", "tz", "subject", "body", "summary",
               "outcome", "related_products", "attachments", "source", "message_id"),
    "tasks": ("id", "event_id", "action", "due_date", "status", "created_at",
              "done_at", "kind", "priority", "note", "is_send"),
    "quotes": ("id", "product_code", "product_name", "price", "currency",
               "unit", "qty", "moq", "packing", "incoterm", "destination",
               "valid_until", "note", "created_at"),
    "email_outbox": ("id", "contact_id", "to_addr", "cc", "subject", "body_text",
                     "status", "approval_status", "send_at_beijing", "sent_at",
                     "smtp_status", "archive_status", "attachments_json",
                     "error", "created_at"),
    "email_inbound": ("id", "contact_id", "from_name", "from_addr", "to_json",
                      "cc_json", "subject", "body_text", "received_at_bj",
                      "kind", "match_status", "attachments_json", "message_id"),
    "whatsapp_outbox": ("id", "contact_id", "recipient_name", "phone_e164",
                        "message", "status", "approval_status", "scheduled_at",
                        "executed_at", "created_at"),
    "whatsapp_inbound": ("id", "contact_id", "phone_e164", "direction",
                         "timestamp_text", "message_type", "body",
                         "attachment_name", "match_status", "created_at"),
}

_FULL_CUSTOMER_FIELDS = ("id", "name", "aliases", "domain", "country",
                         "region", "tz", "customer_type", "size_match",
                         "priority", "score", "status", "source_primary",
                         "source_ref", "group_name", "owner", "excluded",
                         "exclude_reason", "merged_into", "first_touch_at",
                         "last_touch_at", "created_at", "updated_at",
                         "notes", "profile_md")


def full_history_by_id(customer_id: str, *, path: str | Path | None = None) -> dict[str, Any]:
    """Full original customer detail for one exact historical ID, never a send source.

    Unlike the concise historical-context summary, this includes all stored
    events, tasks and communications from the selected snapshot, with full
    message bodies. An incomplete recovery snapshot is prominently identified.
    """
    archive = history_by_id(customer_id, path=path, events_limit=100)
    source, source_type = archive_path(path)
    with _connect_archive(source) as conn:
        customer = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
        if not customer:
            raise LegacyKnowledgeError("洛可历史客户 ID 不存在")
        original = dict(customer)
        full = {"customer": {key: original.get(key) for key in _FULL_CUSTOMER_FIELDS}}
        existing_tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        for table, wanted in _FULL_HISTORY_FIELDS.items():
            if table not in existing_tables:
                full[table] = []
                continue
            available = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if "customer_id" not in available:
                full[table] = []
                continue
            columns = [key for key in wanted if key in available]
            order_field = next((key for key in (
                "occurred_at_bj", "received_at_bj", "sent_at", "executed_at",
                "created_at", "due_date", "id"
            ) if key in available), "id")
            query = (f"SELECT {','.join(columns)} FROM {table} "
                     f"WHERE customer_id=? ORDER BY {order_field} DESC,id DESC")
            full[table] = [dict(row) for row in conn.execute(query, (customer_id,))]
    is_recovery = source_type == "recovery_snapshot_20261005_incomplete"
    return {
        **archive,
        "full_history": full,
        "history_completeness": "partial_snapshot" if is_recovery else "available_archive",
        "history_snapshot_date": "2026-10-05" if is_recovery else None,
        "history_warning": (
            "2026-10-19封存的洛可客户主档文件已缺失；当前读取2026-10-05可验证的旧备份，"
            "后续历史可能未包含，不能视为截至封存日的完整档案。"
        ) if is_recovery else "",
    }


def exact_archive_merge_target(customer_id: str, *, path: str | Path | None = None) -> dict | None:
    """Historical merge pointer only when original archival target name is unique.

    This does NOT prove Lanjing entities can be merged or reactivated.
    """
    if not re.fullmatch(r"CUS-[0-9]+",str(customer_id or "")):
        raise LegacyKnowledgeError("Invalid Luoke historical customer ID")
    archive,_ = archive_path(path)
    with _connect_archive(archive) as conn:
        original=conn.execute("SELECT exclude_reason FROM customers WHERE id=?",
                              (customer_id,)).fetchone()
        if not original:
            return None
        match=re.fullmatch(r"已合并到\s+(.+?)\s*",str(original["exclude_reason"] or ""))
        if not match:
            return None
        exact_name=match.group(1).strip()
        rows=conn.execute(
            "SELECT id,name,COALESCE(LENGTH(TRIM(profile_md)),0) AS profile_length "
            "FROM customers WHERE name=? AND id<>?",
            (exact_name,customer_id),
        ).fetchall()
        if len(rows)!=1:
            return None
        target=dict(rows[0])
        return {"legacy_customer_id":target["id"],"name":target["name"],
                "has_profile":bool(target["profile_length"]),
                "match_basis":"original_explicit_merge_reason_and_unique_exact_archive_name",
                "not_lanjing_merge_authorization":True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--find", help="company name / domain / legacy CUS ID")
    group.add_argument("--show", help="exact legacy customer ID (CUS-nnnn)")
    parser.add_argument("--archive", help="explicit historical snapshot DB path")
    parser.add_argument("--max-events", type=int, default=25)
    options = parser.parse_args()
    try:
        if options.find:
            result = search_customer(options.find, path=options.archive)
        else:
            result = history_by_id(
                options.show, path=options.archive, events_limit=options.max_events
            )
    except LegacyKnowledgeError as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
