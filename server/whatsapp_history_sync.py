"""Safely import cached inbound WhatsApp history into CRM timeline.

Rules:
- every inbound message is staged first;
- only one exact active CRM phone match may auto-write the timeline;
- unmatched/ambiguous identities remain staged for human confirmation;
- an already imported message never regresses to unmatched/ambiguous on re-sync;
- inbound import is read-only with respect to WhatsApp and never creates outbound work.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import re

from db import IdGen, get_conn, now_str
import search as S
import services as SV
import inbound_reply_task_service as IRT
import reply_draft_context_guard as RDG
import referral_workflow_service as RFS
from taxonomy import STATUSES
import whatsapp_scheduler_client as WSC
import luoke_business_context as LBC

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

SOURCE = "wa_history_bridge"
_CN_TS = re.compile(r"^(上午|下午|晚上|早上|中午|凌晨)\s*(\d{1,2}):(\d{2}),?\s*(\d{4})年(\d{1,2})月(\d{1,2})日$")
_UI_TIME_ONLY = re.compile(
    r"^(?:上午|下午|晚上|早上|中午|凌晨)?\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM))?$",
    re.I,
)

UNMATCHED_CLASSIFICATION_RULE_VERSION = "wa-unmatched-classifier-v1"

# Conservative deterministic classifier. A group is hidden only when it has
# BOTH a recognizable external-service/platform category and explicit
# solicitation language. Generic words such as "sales", "price" or "software"
# alone are intentionally insufficient.
_EXTERNAL_CATEGORY_RULES = (
    (
        "tradewheel_platform_sales",
        (
            re.compile(r"\btrade\s*wheel\b", re.I),
            re.compile(r"\btradewheel\b", re.I),
        ),
    ),
    (
        "saas_software_sales",
        (
            re.compile(r"\bsaas\b", re.I),
            re.compile(r"\bcrm\s+software\b", re.I),
            re.compile(r"\berp\s+(?:software|solution|system)\b", re.I),
            re.compile(r"\bsoftware\s+(?:solution|service|platform)\b", re.I),
            re.compile(r"\bautomation\s+software\b", re.I),
        ),
    ),
    (
        "marketing_advertising_sales",
        (
            re.compile(r"\bdigital\s+marketing\b", re.I),
            re.compile(r"\bseo\s+(?:service|services|package|packages)\b", re.I),
            re.compile(r"\blead\s+generation\b", re.I),
            re.compile(r"\bgoogle\s+ads?\b", re.I),
            re.compile(r"\bfacebook\s+ads?\b", re.I),
            re.compile(r"\badvertising\s+(?:service|services|package|packages)\b", re.I),
            re.compile(r"\bwebsite\s+(?:development|design|promotion)\b", re.I),
            re.compile(r"\bsocial\s+media\s+marketing\b", re.I),
        ),
    ),
)

_SOLICITATION_RULES = (
    re.compile(r"\bwe\s+(?:offer|provide|specialize\s+in|can\s+help)\b", re.I),
    re.compile(r"\bour\s+(?:service|services|package|packages|plan|plans)\b", re.I),
    re.compile(r"\b(?:book|schedule)\s+(?:a\s+)?(?:free\s+)?demo\b", re.I),
    re.compile(r"\bfree\s+(?:demo|trial|consultation)\b", re.I),
    re.compile(r"\b(?:premium|paid)\s+(?:membership|package|plan)\b", re.I),
    re.compile(r"\b(?:buyer|business)\s+leads?\b", re.I),
    re.compile(r"\bpromot(?:e|ing)\s+(?:your|the)\s+(?:business|company|products?|website)\b", re.I),
    re.compile(r"\bgrow\s+your\s+(?:business|sales|online\s+presence)\b", re.I),
    re.compile(r"\binterested\s+in\s+(?:our|a)\s+(?:service|services|package|plan)\b", re.I),
    re.compile(r"\bregister\s+(?:yourself|your\s+company|company)\s+on\s+trade\s*wheel\b", re.I),
    re.compile(r"\binternational\s+sales\s+manager\s+at\s+trade\s*wheel(?:\.com)?\b", re.I),
    re.compile(r"\bwould\s+you\s+like\s+(?:a|to)\b", re.I),
    re.compile(r"\bcan\s+i\s+(?:send|share)\s+(?:you\s+)?(?:our|a)\s+(?:proposal|quotation|package|plan)\b", re.I),
)


def classify_unmatched_external(group: dict) -> dict:
    if str(group.get("status") or "") == "ambiguous":
        return {
            "classification": "unclassified",
            "reason": "号码同时命中多个 CRM 联系人；身份冲突优先，禁止自动隐藏",
            "rule_version": UNMATCHED_CLASSIFICATION_RULE_VERSION,
            "hide_from_attention": False,
            "evidence": {
                "categories": [],
                "category_matches": [],
                "solicitation_matches": [],
            },
        }

    messages = [
        str(x.get("body") or "").strip()
        for x in (group.get("recent_messages") or [])
        if str(x.get("body") or "").strip()
    ]
    latest = str(group.get("latest_message") or "").strip()
    if latest and latest not in messages:
        messages.insert(0, latest)
    text = "\n".join(messages)

    categories = []
    category_evidence = []
    for category, patterns in _EXTERNAL_CATEGORY_RULES:
        hits = [m.group(0) for pattern in patterns for m in pattern.finditer(text)]
        if hits:
            categories.append(category)
            category_evidence.extend(hits)

    solicitation_evidence = [
        m.group(0)
        for pattern in _SOLICITATION_RULES
        for m in pattern.finditer(text)
    ]

    if categories and solicitation_evidence:
        return {
            "classification": "irrelevant_external",
            "reason": (
                "明确外部商业服务/平台推销："
                + ",".join(sorted(set(categories)))
            ),
            "rule_version": UNMATCHED_CLASSIFICATION_RULE_VERSION,
            "hide_from_attention": True,
            "evidence": {
                "categories": sorted(set(categories)),
                "category_matches": list(dict.fromkeys(category_evidence))[:8],
                "solicitation_matches": list(dict.fromkeys(solicitation_evidence))[:8],
            },
        }

    return {
        "classification": "unclassified",
        "reason": (
            "没有同时满足外部服务类别证据和明确推销意图；保留身份确认"
        ),
        "rule_version": UNMATCHED_CLASSIFICATION_RULE_VERSION,
        "hide_from_attention": False,
        "evidence": {
            "categories": sorted(set(categories)),
            "category_matches": list(dict.fromkeys(category_evidence))[:8],
            "solicitation_matches": list(dict.fromkeys(solicitation_evidence))[:8],
        },
    }


_CUSTOMER_DOMAIN_RULES = (
    re.compile(r"\bpolymer\s+additives?\b", re.I),
    re.compile(r"\bplastic\s+additives?\b", re.I),
    re.compile(r"\bantioxidants?\b", re.I),
    re.compile(r"\b(?:hals|hindered\s+amine\s+light\s+stabilizers?)\b", re.I),
    re.compile(r"\blight\s+stabilizers?\b", re.I),
    re.compile(r"\buv\s+(?:absorbers?|stabilizers?)\b", re.I),
    re.compile(r"\bflame\s+retardants?\b", re.I),
    re.compile(r"\bmasterbatch(?:es)?\b", re.I),
    re.compile(r"\b(?:pvc|pet|polyolefin|polypropylene|polyethylene)\b", re.I),
    re.compile(r"\b(?:cable|coating|adhesive)\s+(?:additives?|application|grade|compound)\b", re.I),
)

_CUSTOMER_INTENT_RULES = (
    re.compile(r"\b(?:quote|quotation|price|pricing|offer)\b", re.I),
    re.compile(r"\b(?:sample|samples)\b", re.I),
    re.compile(r"\b(?:tds|msds|sds|coa)\b", re.I),
    re.compile(r"\bmoq\b", re.I),
    re.compile(r"\b(?:purchase|purchasing|procure|procurement|sourcing|source|supplier|supply)\b", re.I),
    re.compile(r"\b(?:order|quantity|qty|requirement|requirements)\b", re.I),
    re.compile(r"\b(?:availability|available|stock|lead\s*time)\b", re.I),
    re.compile(r"\b(?:cif|fob|cnf|cfr|exw)\b", re.I),
    re.compile(r"\b(?:payment|proforma\s+invoice|\bpi\b)\b", re.I),
    re.compile(r"\b(?:shipment|shipping|delivery|dispatch)\b", re.I),
    re.compile(r"\b(?:technical\s+data|specification|specifications|spec|testing|trial|application|dosage)\b", re.I),
    re.compile(r"\b(?:cas\s*(?:no\.?|number)?|grade)\b", re.I),
)


def _group_message_text(group: dict) -> str:
    messages = [
        str(x.get("body") or "").strip()
        for x in (group.get("recent_messages") or [])
        if str(x.get("body") or "").strip()
    ]
    latest = str(group.get("latest_message") or "").strip()
    if latest and latest not in messages:
        messages.insert(0, latest)
    return "\n".join(messages)


def _catalog_product_mentions(conn, text: str) -> list[str]:
    value = str(text or "")
    found = list(LBC.product_mentions(value))
    upper = value.upper()
    for row in LBC.allowed_products(conn):
        code = str(row.get("code") or "").strip()
        if not code or code.upper() in found:
            continue
        # Bare numeric grades such as 1010 are too ambiguous for an unknown
        # WhatsApp identity. Require at least one letter for catalog-only hits.
        if not any(ch.isalpha() for ch in code):
            continue
        pattern = re.compile(
            r"(?<![A-Z0-9])" + re.escape(code.upper()) + r"(?![A-Z0-9])",
            re.I,
        )
        if pattern.search(upper):
            found.append(code.upper())
    return list(dict.fromkeys(found))[:12]


def _crm_customer_mentions(conn, text: str) -> list[str]:
    value = str(text or "")
    if not value:
        return []
    hits = []
    for row in conn.execute(
        """SELECT id,name FROM customers
           WHERE excluded=0 AND merged_into IS NULL
             AND trim(COALESCE(name,''))<>''
           ORDER BY length(name) DESC,id"""
    ).fetchall():
        name = str(row["name"] or "").strip()
        if len(re.sub(r"\W+", "", name, flags=re.UNICODE)) < 5:
            continue
        if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", value, re.I):
            hits.append(f"{row['id']}:{name}")
        if len(hits) >= 8:
            break
    return hits


def classify_unmatched_customer_relevance(conn, group: dict) -> dict:
    if str(group.get("status") or "") == "ambiguous":
        return {
            "classification": "identity_conflict",
            "reason": "号码同时命中多个 CRM 联系人；身份冲突必须人工确认",
            "rule_version": UNMATCHED_CLASSIFICATION_RULE_VERSION,
            "hide_from_attention": False,
            "attention_reason": "identity_conflict",
            "evidence": {
                "product_mentions": [],
                "domain_matches": [],
                "intent_matches": [],
                "crm_customer_mentions": [],
            },
        }

    external = classify_unmatched_external(group)
    if external.get("classification") == "irrelevant_external":
        external["attention_reason"] = "irrelevant_external"
        return external

    text = _group_message_text(group)
    products = _catalog_product_mentions(conn, text)
    domain_matches = [
        m.group(0)
        for pattern in _CUSTOMER_DOMAIN_RULES
        for m in pattern.finditer(text)
    ]
    intent_matches = [
        m.group(0)
        for pattern in _CUSTOMER_INTENT_RULES
        for m in pattern.finditer(text)
    ]
    customer_mentions = _crm_customer_mentions(conn, text)
    business_context = bool(products or domain_matches or customer_mentions)
    business_intent = bool(intent_matches)

    if business_context and business_intent:
        return {
            "classification": "suspected_customer_reply",
            "reason": "消息同时包含洛可业务/产品上下文与客户采购/技术动作，但号码无法唯一关联",
            "rule_version": UNMATCHED_CLASSIFICATION_RULE_VERSION,
            "hide_from_attention": False,
            "attention_reason": "suspected_customer_reply",
            "evidence": {
                "product_mentions": products,
                "domain_matches": list(dict.fromkeys(domain_matches))[:10],
                "intent_matches": list(dict.fromkeys(intent_matches))[:10],
                "crm_customer_mentions": customer_mentions,
            },
        }

    return {
        "classification": "low_signal",
        "reason": "缺少同时成立的洛可业务上下文与客户采购/技术动作；保留审计但不占用 Attention Center",
        "rule_version": UNMATCHED_CLASSIFICATION_RULE_VERSION,
        "hide_from_attention": True,
        "attention_reason": "low_signal",
        "evidence": {
            "product_mentions": products,
            "domain_matches": list(dict.fromkeys(domain_matches))[:10],
            "intent_matches": list(dict.fromkeys(intent_matches))[:10],
            "crm_customer_mentions": customer_mentions,
            "external_category_evidence": (external.get("evidence") or {}).get("categories") or [],
        },
    }


def _digits(v):
    return re.sub(r"\D", "", str(v or ""))


def _is_ui_time_artifact(body, raw_timestamp):
    """Ignore contact-card/UI timestamp text accidentally surfaced as message body."""
    b = str(body or "").strip()
    t = str(raw_timestamp or "").strip()
    if not b or not t or not _UI_TIME_ONLY.fullmatch(b):
        return False
    compact_b = re.sub(r"\s+", "", b).lower()
    compact_t = re.sub(r"\s+", "", t).lower()
    return compact_b in compact_t



def unmatched_identity_groups(conn, *, limit: int = 100, recent_per_group: int = 5) -> list[dict]:
    """Read-only phone-level projection of staged unmatched/ambiguous inbound WA.

    Raw whatsapp_inbound rows remain the source of truth. One phone appears at
    most once here; the newest staged row remains the actionable ref_id so
    existing candidate/confirm flows continue to work.
    """
    cap = max(1, min(int(limit or 100), 500))
    recent_cap = max(1, min(int(recent_per_group or 5), 20))
    phones = [
        dict(r) for r in conn.execute(
            """SELECT phone_e164,COUNT(*) message_count,
                      MIN(created_at) first_created_at,
                      MAX(updated_at) latest_updated_at,
                      SUM(CASE WHEN match_status='ambiguous' THEN 1 ELSE 0 END) ambiguous_count
               FROM whatsapp_inbound
               WHERE match_status IN ('unmatched','ambiguous')
               GROUP BY phone_e164
               ORDER BY latest_updated_at DESC,phone_e164
               LIMIT ?""",
            (cap,),
        ).fetchall()
    ]
    groups: list[dict] = []
    for meta in phones:
        phone = str(meta.get("phone_e164") or "")
        rows = [
            dict(r) for r in conn.execute(
                """SELECT id,message_key,timestamp_text,message_type,body,
                          attachment_name,match_status,created_at,updated_at
                   FROM whatsapp_inbound
                   WHERE phone_e164=?
                     AND match_status IN ('unmatched','ambiguous')
                   ORDER BY updated_at DESC,id DESC""",
                (phone,),
            ).fetchall()
        ]
        if not rows:
            continue

        def ts_key(row: dict):
            parsed = _parse_local_timestamp(row.get("timestamp_text"))
            if parsed:
                return (1, parsed.strftime("%Y-%m-%d %H:%M:%S"), str(row.get("updated_at") or ""), str(row.get("id") or ""))
            return (0, str(row.get("updated_at") or ""), str(row.get("created_at") or ""), str(row.get("id") or ""))

        chronological = sorted(rows, key=ts_key)
        first = chronological[0]
        latest = chronological[-1]
        recent = list(reversed(chronological[-recent_cap:]))
        status = "ambiguous" if any(
            str(x.get("match_status") or "") == "ambiguous" for x in rows
        ) else "unmatched"
        first_ts = str(first.get("timestamp_text") or first.get("created_at") or "")
        latest_ts = str(latest.get("timestamp_text") or latest.get("updated_at") or "")
        group = {
            "group_key": f"wa-inbound-phone:{phone}",
            "phone_e164": phone,
            "status": status,
            "message_count": len(rows),
            "ambiguous_count": sum(
                1 for x in rows if str(x.get("match_status") or "") == "ambiguous"
            ),
            "unmatched_count": sum(
                1 for x in rows if str(x.get("match_status") or "") == "unmatched"
            ),
            "first_timestamp": first_ts or None,
            "latest_timestamp": latest_ts or None,
            "time_range": (
                first_ts if first_ts == latest_ts
                else f"{first_ts or '未知'} → {latest_ts or '未知'}"
            ),
            "latest_inbound_id": latest.get("id"),
            "latest_message_id": latest.get("message_key"),
            "latest_message": str(latest.get("body") or ""),
            "latest_message_type": latest.get("message_type"),
            "latest_attachment_name": latest.get("attachment_name"),
            "updated_at": latest.get("updated_at") or meta.get("latest_updated_at"),
            "recent_messages": [
                {
                    "id": x.get("id"),
                    "message_key": x.get("message_key"),
                    "timestamp": x.get("timestamp_text"),
                    "message_type": x.get("message_type"),
                    "body": x.get("body"),
                    "attachment_name": x.get("attachment_name"),
                    "match_status": x.get("match_status"),
                }
                for x in recent
            ],
        }
        classification_input = dict(group)
        classification_input["recent_messages"] = [
            {"body": x.get("body")} for x in rows
        ]
        group.update(
            classify_unmatched_customer_relevance(conn, classification_input)
        )
        groups.append(group)
    groups.sort(
        key=lambda x: (str(x.get("updated_at") or ""), str(x.get("phone_e164") or "")),
        reverse=True,
    )
    return groups[:cap]


def _contacts_for_phone(conn, phone):
    p = _digits(phone)
    out = []
    for r in conn.execute("""SELECT ct.*,c.merged_into,c.excluded,
               c.status customer_status,c.tz customer_tz,
               c.first_touch_at customer_first_touch_at,c.last_touch_at customer_last_touch_at
        FROM contacts ct JOIN customers c ON c.id=ct.customer_id""").fetchall():
        if p and p in {_digits(r['whatsapp']), _digits(r['phone'])} and not r['merged_into'] and not r['excluded']:
            out.append(r)
    return out


def _parse_local_timestamp(value):
    text = str(value or "").strip()
    if not text:
        return None
    m = _CN_TS.fullmatch(text)
    if m:
        ap, hour, minute, year, month, day = m.groups()
        hour = int(hour)
        if ap in {"下午", "晚上"} and hour < 12:
            hour += 12
        elif ap == "中午" and hour < 12:
            hour += 12
        elif ap in {"上午", "早上", "凌晨"} and hour == 12:
            hour = 0
        try:
            return datetime.datetime(int(year), int(month), int(day), hour, int(minute))
        except ValueError:
            return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%I:%M %p, %m/%d/%Y", "%I:%M %p, %m/%d/%y",
    ):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            pass
    return None


def _event_times(contact, raw_timestamp):
    raw = str(raw_timestamp or "").strip() or None
    parsed = _parse_local_timestamp(raw)
    local_iso = parsed.strftime("%Y-%m-%d %H:%M:%S") if parsed else None
    tz_name = str(contact['customer_tz'] or "").strip() or None
    bj = None
    if parsed and tz_name and ZoneInfo is not None:
        try:
            local = parsed.replace(tzinfo=ZoneInfo(tz_name))
            bj = local.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            bj = None
    return bj, local_iso or raw, tz_name, local_iso


def _advance_customer(conn, customer_id, touch_when):
    row = conn.execute("SELECT status,first_touch_at,last_touch_at FROM customers WHERE id=?", (customer_id,)).fetchone()
    if not row:
        return False, False
    old_status = row['status'] or ""
    new_status = old_status
    try:
        if not old_status or STATUSES.index(old_status) < STATUSES.index("已回复"):
            new_status = "已回复"
    except ValueError:
        new_status = "已回复"

    first = row['first_touch_at']
    last = row['last_touch_at']
    touch_changed = False
    if touch_when:
        first2 = first or touch_when
        try:
            last2 = max(x for x in (last, touch_when) if x)
        except ValueError:
            last2 = touch_when
        touch_changed = first2 != first or last2 != last
        first, last = first2, last2

    if new_status != old_status or touch_changed:
        conn.execute("UPDATE customers SET status=?,first_touch_at=?,last_touch_at=?,updated_at=? WHERE id=?",
                     (new_status, first, last, now_str(), customer_id))
    if new_status != old_status:
        SV.log_change(conn, "customers", customer_id, "status", old_status, new_status,
                      reason="收到真实 WhatsApp 客户消息（历史只读同步）", actor="system")
    return new_status != old_status, touch_changed


def import_inbound(phone_e164: str, limit: int = 200) -> dict:
    history = WSC.history_messages(phone_e164, limit=limit)
    phone = _digits(phone_e164)
    conn = get_conn()
    try:
        matches = _contacts_for_phone(conn, phone)
        contact = matches[0] if len(matches) == 1 else None
        imported = []
        deduped = staged = preserved = status_advanced = touch_updated = ignored_ui_artifacts = 0
        referrals_handled = referral_drafts = referral_errors = 0
        unmatched = ambiguous = tasks_closed = 0
        blocked_running_tasks = []
        reply_task_ids = []
        reply_tasks_created = 0
        reply_tasks_skipped_ack = 0
        stale_email_assists = stale_wa_assists = 0
        email_drafts_cancelled = wa_drafts_cancelled = 0
        wa_cancel_requests = 0
        context_attention = []

        for m in history.get('messages') or []:
            if str(m.get('direction') or '').lower() not in {'in', 'inbound'}:
                continue
            key = str(m.get('message_key') or m.get('messageKey') or '').strip()
            if not key:
                continue
            body = str(m.get('text') or '')
            attachment = m.get('attachment_name') or m.get('attachmentName')
            timestamp = m.get('timestamp_text') or m.get('timestamp')
            message_type = str(m.get('message_type') or m.get('type') or 'text')
            metadata = m.get('metadata') if isinstance(m.get('metadata'), dict) else {}
            if not metadata and m.get('metadata_json'):
                try:
                    metadata = json.loads(m.get('metadata_json') or '{}')
                except (TypeError, json.JSONDecodeError):
                    metadata = {}
            metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
            event_body = body
            event_attachments = []
            if attachment:
                event_attachments.append(attachment)
            if message_type == 'contact_card':
                card = {
                    'type': 'contact_card',
                    'contactName': str(metadata.get('contactName') or body or '').strip() or None,
                    'phoneE164': str(metadata.get('phoneE164') or '').strip() or None,
                }
                event_attachments.append(card)
                details = [x for x in [card['contactName'], f"+{card['phoneE164']}" if card['phoneE164'] else None] if x]
                event_body = 'Shared contact: ' + ' / '.join(details) if details else 'Shared contact'
            wid = 'WAI-' + hashlib.sha256(f"{phone}|{key}".encode()).hexdigest()[:16]
            status = 'matched' if contact else ('ambiguous' if len(matches) > 1 else 'unmatched')
            existing_stage = conn.execute(
                "SELECT * FROM whatsapp_inbound WHERE phone_e164=? AND message_key=?", (phone, key)
            ).fetchone()

            if _is_ui_time_artifact(body, timestamp):
                conn.execute("""INSERT INTO whatsapp_inbound
                  (id,phone_e164,message_key,direction,timestamp_text,message_type,body,attachment_name,metadata_json,content_hash,
                   match_status,customer_id,contact_id,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(phone_e164,message_key) DO UPDATE SET
                   timestamp_text=excluded.timestamp_text,message_type=excluded.message_type,body=excluded.body,
                   attachment_name=excluded.attachment_name,metadata_json=excluded.metadata_json,content_hash=excluded.content_hash,
                   match_status='ignored_ui_artifact',customer_id=excluded.customer_id,contact_id=excluded.contact_id,
                   updated_at=excluded.updated_at""",
                  (wid, phone, key, 'inbound', timestamp, message_type, body,
                   attachment, metadata_json, m.get('content_hash') or m.get('contentHash'), 'ignored_ui_artifact',
                   contact['customer_id'] if contact else None, contact['id'] if contact else None,
                   now_str(), now_str()))
                staged += 1
                ignored_ui_artifacts += 1
                continue

            if existing_stage and existing_stage['event_id']:
                stage_changed = (
                    str(existing_stage['message_type'] or '') != message_type
                    or str(existing_stage['body'] or '') != body
                    or str(existing_stage['attachment_name'] or '') != str(attachment or '')
                    or str(existing_stage['metadata_json'] or '{}') != metadata_json
                    or str(existing_stage['content_hash'] or '') != str(m.get('content_hash') or m.get('contentHash') or '')
                )
                conn.execute("""UPDATE whatsapp_inbound SET timestamp_text=?,message_type=?,body=?,attachment_name=?,
                    metadata_json=?,content_hash=?,match_status='imported',updated_at=? WHERE phone_e164=? AND message_key=?""",
                    (timestamp, message_type, body, attachment, metadata_json,
                     m.get('content_hash') or m.get('contentHash'), now_str(), phone, key))
                event = conn.execute(
                    "SELECT id,customer_id,contact_id,occurred_at_bj FROM events WHERE id=?", (existing_stage['event_id'],)
                ).fetchone()
                if event:
                    if stage_changed:
                        conn.execute(
                            """UPDATE events SET body=?,attachments=?,summary=? WHERE id=?""",
                            (
                                event_body,
                                json.dumps(event_attachments, ensure_ascii=False) if event_attachments else None,
                                'WhatsApp 客户消息已自动入库',
                                event['id'],
                            ),
                        )
                        S.index_events(conn, [event['id']])
                        if message_type == 'contact_card':
                            try:
                                referral = RFS.process_customer_referral(
                                    conn,
                                    customer_id=event['customer_id'],
                                    source_channel='whatsapp',
                                    source_event_id=event['id'],
                                    source_contact_id=event['contact_id'] or existing_stage['contact_id'],
                                    source_inbound_id=existing_stage['id'],
                                    review_task_id=None,
                                )
                                referrals_handled += int(bool(referral.get('handled')))
                                referral_drafts += int(bool(referral.get('email_outbox_id')) and not referral.get('duplicate'))
                            except Exception as referral_error:
                                referral_errors += 1
                                print("[referral-whatsapp-enrich]", existing_stage['id'], referral_error)
                    task_result = IRT.close_stale_no_reply_tasks(
                        conn, event['customer_id'], reply_event_id=event['id'], reply_at_bj=event['occurred_at_bj']
                    )
                    tasks_closed += len(task_result['closed'])
                    blocked_running_tasks.extend(task_result['blockedRunning'])
                staged += 1
                preserved += 1
                deduped += 1
                continue

            conn.execute("""INSERT INTO whatsapp_inbound
              (id,phone_e164,message_key,direction,timestamp_text,message_type,body,attachment_name,metadata_json,content_hash,
               match_status,customer_id,contact_id,created_at,updated_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(phone_e164,message_key) DO UPDATE SET
               timestamp_text=excluded.timestamp_text,message_type=excluded.message_type,body=excluded.body,
               attachment_name=excluded.attachment_name,metadata_json=excluded.metadata_json,content_hash=excluded.content_hash,
               match_status=excluded.match_status,customer_id=excluded.customer_id,contact_id=excluded.contact_id,
               updated_at=excluded.updated_at""",
              (wid, phone, key, 'inbound', timestamp, message_type, body,
               attachment, metadata_json, m.get('content_hash') or m.get('contentHash'), status,
               contact['customer_id'] if contact else None, contact['id'] if contact else None,
               now_str(), now_str()))
            staged += 1

            if not contact:
                if len(matches) > 1:
                    ambiguous += 1
                else:
                    unmatched += 1
                continue

            source_hash = hashlib.sha256(f"{SOURCE}|{phone}|{key}".encode()).hexdigest()
            existing_event = conn.execute(
                "SELECT id,customer_id,contact_id,occurred_at_bj,occurred_at_local FROM events WHERE source_hash=?",
                (source_hash,),
            ).fetchone()
            if existing_event:
                conn.execute("""UPDATE whatsapp_inbound SET event_id=?,match_status='imported',customer_id=?,contact_id=?,updated_at=?
                    WHERE phone_e164=? AND message_key=?""",
                    (existing_event['id'], existing_event['customer_id'], existing_event['contact_id'], now_str(), phone, key))
                advanced, touched = _advance_customer(
                    conn, existing_event['customer_id'], existing_event['occurred_at_bj']
                )
                task_result = IRT.close_stale_no_reply_tasks(
                    conn, existing_event['customer_id'], reply_event_id=existing_event['id'],
                    reply_at_bj=existing_event['occurred_at_bj'],
                )
                tasks_closed += len(task_result['closed'])
                blocked_running_tasks.extend(task_result['blockedRunning'])
                status_advanced += int(advanced)
                touch_updated += int(touched)
                deduped += 1
                continue

            occurred_bj, occurred_local, tz_name, local_iso = _event_times(contact, timestamp)
            eid = IdGen(conn, 'events', 'EVT').next()
            conn.execute("""INSERT INTO events
              (id,customer_id,contact_id,channel,direction,event_type,occurred_at_bj,occurred_at_local,tz,
               subject,body,summary,attachments,outcome,message_id,source,source_hash,created_at)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (eid, contact['customer_id'], contact['id'], 'whatsapp', 'in', '客户回复', occurred_bj,
               occurred_local, tz_name, None, event_body, 'WhatsApp 客户消息已自动入库',
                json.dumps(event_attachments, ensure_ascii=False) if event_attachments else None,
               '只读历史同步；未执行自动回复', key, SOURCE, source_hash, now_str()))
            S.index_events(conn, [eid])
            imported.append(eid)
            conn.execute("""UPDATE whatsapp_inbound SET event_id=?,match_status='imported',customer_id=?,contact_id=?,updated_at=?
                WHERE phone_e164=? AND message_key=?""",
                (eid, contact['customer_id'], contact['id'], now_str(), phone, key))
            advanced, touched = _advance_customer(conn, contact['customer_id'], occurred_bj)
            invalidation = RDG.invalidate_for_new_reply(
                conn, contact['customer_id'], new_event_id=eid, new_reply_at_bj=occurred_bj,
            )
            stale_email_assists += invalidation['staleEmailAssists']
            stale_wa_assists += invalidation['staleWhatsAppAssists']
            email_drafts_cancelled += invalidation['emailDraftsCancelled']
            wa_drafts_cancelled += invalidation['whatsappDraftsCancelled']
            wa_cancel_requests += invalidation['whatsappCancellationRequested']
            context_attention.extend(invalidation['needsAttention'])
            task_result = IRT.close_stale_no_reply_tasks(
                conn, contact['customer_id'], reply_event_id=eid, reply_at_bj=occurred_bj,
            )
            review = IRT.ensure_reply_review_task(
                conn, contact['customer_id'], reply_event_id=eid, channel='whatsapp',
                body=event_body, reply_at_bj=occurred_bj,
            )
            if review.get('id') and review['id'] not in reply_task_ids:
                reply_task_ids.append(review['id'])
            reply_tasks_created += int(review.get('created', False))
            reply_tasks_skipped_ack += int(review.get('acknowledgementOnly', False))
            try:
                referral = RFS.process_customer_referral(
                    conn,
                    customer_id=contact['customer_id'],
                    source_channel='whatsapp',
                    source_event_id=eid,
                    source_contact_id=contact['id'],
                    source_inbound_id=wid,
                    review_task_id=review.get('id'),
                )
                referrals_handled += int(bool(referral.get('handled')))
                referral_drafts += int(bool(referral.get('email_outbox_id')))
            except Exception as referral_error:
                referral_errors += 1
                print("[referral-whatsapp]", wid, referral_error)
            tasks_closed += len(task_result['closed'])
            blocked_running_tasks.extend(task_result['blockedRunning'])
            status_advanced += int(advanced)
            touch_updated += int(touched)

        conn.commit()
        reason = None if contact else ("ambiguous_contact" if len(matches) > 1 else "no_unique_contact")
        return {
            "ok": True, "linked": bool(contact), "reason": reason, "candidateCount": len(matches),
            "staged": staged, "imported": len(imported), "eventIds": imported, "deduped": deduped,
            "preservedImported": preserved, "unmatched": unmatched, "ambiguous": ambiguous,
            "ignoredUiArtifacts": ignored_ui_artifacts,
            "referralsHandled": referrals_handled, "referralDrafts": referral_drafts,
            "referralErrors": referral_errors,
            "statusAdvanced": status_advanced, "touchUpdated": touch_updated,
            "tasksClosed": tasks_closed, "blockedRunningTasks": sorted(set(blocked_running_tasks)),
            "replyTaskIds": reply_task_ids, "replyTasksCreated": reply_tasks_created,
            "replyTasksSkippedAck": reply_tasks_skipped_ack,
            "staleEmailAssists": stale_email_assists, "staleWhatsAppAssists": stale_wa_assists,
            "emailDraftsCancelled": email_drafts_cancelled, "whatsappDraftsCancelled": wa_drafts_cancelled,
            "whatsappCancellationRequested": wa_cancel_requests,
            "contextInvalidationNeedsAttention": sorted(set(context_attention)),
        }
    finally:
        conn.close()


def known_inbound_phones(conn, *, limit: int = 30) -> list[str]:
    """Return a bounded set of CRM-known WA chats worth refreshing.

    This deliberately does not enumerate every contact phone. A chat must have
    either an existing CRM WA outbox relationship or prior staged/imported WA
    inbound history. The bridge call made by import_inbound reads cached
    history only; it never starts a browser history job.
    """
    cap = max(1, min(int(limit or 30), 100))
    rows = conn.execute(
        """WITH known AS (
             SELECT phone_e164 phone,MAX(COALESCE(updated_at,created_at,'')) touched
             FROM whatsapp_outbox
             WHERE TRIM(COALESCE(phone_e164,''))<>''
               AND status IN (
                 'scheduled','sending','awaiting_confirmation','sent','failed'
               )
             GROUP BY phone_e164
             UNION ALL
             SELECT phone_e164 phone,MAX(COALESCE(updated_at,created_at,'')) touched
             FROM whatsapp_inbound
             WHERE TRIM(COALESCE(phone_e164,''))<>''
               AND match_status IN (
                 'matched','imported','unmatched','ambiguous'
               )
             GROUP BY phone_e164
           )
           SELECT phone,MAX(touched) touched
           FROM known
           GROUP BY phone
           ORDER BY touched DESC,phone
           LIMIT ?""",
        (cap,),
    ).fetchall()
    return [
        str(r["phone"] or "").strip()
        for r in rows
        if str(r["phone"] or "").strip()
    ]


def sync_known_inbound(
    *,
    limit: int = 30,
    history_limit: int = 120,
) -> dict:
    """Refresh only known WA conversations from the bridge's cached history."""
    conn = get_conn()
    try:
        phones = known_inbound_phones(conn, limit=limit)
    finally:
        conn.close()

    items = []
    for phone in phones:
        try:
            items.append({
                "phone_e164": phone,
                **import_inbound(
                    phone,
                    limit=max(1, min(int(history_limit or 120), 200)),
                ),
            })
        except Exception as exc:
            items.append({
                "phone_e164": phone,
                "ok": False,
                "error": str(exc),
            })
    return {
        "ok": not any(x.get("ok") is False for x in items),
        "checked": len(items),
        "imported": sum(int(x.get("imported") or 0) for x in items),
        "staged": sum(int(x.get("staged") or 0) for x in items),
        "reply_tasks_created": sum(
            int(x.get("replyTasksCreated") or 0) for x in items
        ),
        "referral_drafts": sum(
            int(x.get("referralDrafts") or 0) for x in items
        ),
        "items": items,
        "source": "known_cached_whatsapp_history",
        "starts_history_jobs": False,
    }

def confirm_identity(inbound_id: str, contact_id: str) -> dict:
    """Human-confirm one staged WA identity, then reuse the normal deduped importer."""
    conn = get_conn()
    try:
        item = conn.execute("SELECT * FROM whatsapp_inbound WHERE id=?", (inbound_id,)).fetchone()
        if not item:
            raise KeyError('whatsapp_inbound not found')
        contact = conn.execute("""SELECT ct.*,c.merged_into,c.excluded FROM contacts ct
            JOIN customers c ON c.id=ct.customer_id WHERE ct.id=?""", (contact_id,)).fetchone()
        if not contact:
            raise KeyError('contact not found')
        if contact['merged_into'] or contact['excluded']:
            raise ValueError('目标联系人所属客户已合并或排除')
        phone = _digits(item['phone_e164'])
        existing_wa = _digits(contact['whatsapp'])
        if existing_wa and existing_wa != phone:
            raise ValueError(f"联系人已有不同 WhatsApp 号码：{contact['whatsapp']}")
        conflicts = [r for r in _contacts_for_phone(conn, phone) if r['id'] != contact_id]
        if conflicts:
            raise ValueError('该 WhatsApp 号码已属于其他有效联系人')
        if not existing_wa:
            new_wa = '+' + phone
            conn.execute("UPDATE contacts SET whatsapp=? WHERE id=?", (new_wa, contact_id))
            SV.log_change(conn, "contacts", contact_id, "whatsapp", contact['whatsapp'], new_wa,
                          reason=f"人工确认 WhatsApp 入站身份 {inbound_id}", actor="web")
        SV.log_change(conn, "whatsapp_inbound", inbound_id, "match_status", item['match_status'], "matched",
                      reason=f"人工确认归属到联系人 {contact_id}", actor="web")
        conn.execute("""UPDATE whatsapp_inbound SET customer_id=?,contact_id=?,match_status='matched',updated_at=?
            WHERE phone_e164=? AND event_id IS NULL""",
            (contact['customer_id'], contact_id, now_str(), phone))
        conn.commit()
    finally:
        conn.close()
    result = import_inbound(phone, limit=200)
    result['confirmedInboundId'] = inbound_id
    result['confirmedContactId'] = contact_id
    return result
