"""General CRM Task Worker foundation (P1).

Phase 1 is intentionally shadow-only: it classifies and queues ordinary CRM
tasks but does not mutate business state, create drafts, approve, schedule, or
send. Claim/lease helpers are implemented for later Safe Write / Draft phases.
"""
from __future__ import annotations

from contextlib import closing
import datetime
import hashlib
import json
import os
import re
import threading
import uuid
from email.utils import getaddresses
from typing import Any

from db import IdGen, get_conn, now_str
import approval_budget_service as ABS
import customer_lifecycle_service as CLS
import customer_cadence_service as CCS
from importers import common as C
import crm_contact_research_service as CRS
import email_bounce_service as EBS
import email_ai_provider as AIP
import email_mcp_client as EMC
import multi_sales_email_dispatch as PERSONAL_EMAIL
import email_result_service as EMRS
import emailcheck as EC
import inbound_reply_task_service as IRTS
import linkedin_outreach_service as LOS
import notification_service as NS
import opportunity_service as OPS
import opportunity_execution_service as OES
import opportunity_commercial_service as OCS
import opportunity_task_service as OTS
import prospect_whatsapp_lookup as PWL
import prospect_score_service as PSS
import services as SV
import task_rule_policy as TRP
import task_gate_service as TGS
import whatsapp_result_sync as WRS
import whatsapp_scheduler_client as WSC


RULE_VERSION = "task-classifier-v1"
AUTO_INTERVAL_SECONDS = max(60, int(os.getenv("CRM_TASK_WORK_INTERVAL_SECONDS", "600")))
AUTO_BATCH_LIMIT = max(1, min(50, int(os.getenv("CRM_TASK_WORK_BATCH_LIMIT", "10"))))
AUTO_BACKGROUND_ENABLED = os.getenv("CRM_TASK_WORK_BACKGROUND", "1").strip().lower() not in {
    "0", "false", "no", "off",
}
WORKER_MODE = os.getenv("CRM_TASK_WORK_MODE", "shadow").strip().lower() or "shadow"
LEASE_SECONDS = max(60, int(os.getenv("CRM_TASK_WORK_LEASE_SECONDS", "300")))
STALE_DAYS = max(7, int(os.getenv("CRM_TASK_WORK_STALE_DAYS", "30")))

SUPPORTED_AUTO_TYPES = {
    "waiting_reply",
    "no_reply_followup",
    "reply_review",
    "bounce_recovery",
    "contact_research",
    "internal_review",
    "low_frequency_review",
    "pause_if_no_change",
    "first_touch",
    "referral_followup",
    "opportunity_stage",
}
MANUAL_TYPES = {"human_only", "linkedin_manual", "phone_manual", "web_form_manual"}
QUEUE_BUCKETS = (
    "auto_due", "auto_future", "awaiting_approval", "needs_human",
    "blocked", "paused", "stale", "unsupported",
)
BOUNCE_GATE_SNAPSHOT_PREFIX = "bounce_gate_snapshot="
BOUNCE_GATE_VERSION = "bounce-gate-v1"

_process_lock = threading.Lock()


def _dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _now(now: datetime.datetime | None = None) -> datetime.datetime:
    return now or datetime.datetime.now()


def _task_text(task: dict) -> str:
    return " ".join(
        str(task.get(k) or "") for k in ("action", "note", "kind")
    ).strip()


_URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.I)


def _urls_from_text(text: str | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in _URL_RE.findall(str(text or "")):
        url = raw.rstrip(".,;:，。；：")
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _linkedin_url_from_text(text: str | None) -> str | None:
    urls = [x for x in _urls_from_text(text) if "linkedin.com/" in x.lower()]
    if not urls:
        return None
    personal = next((x for x in urls if "/in/" in x.lower()), None)
    return personal or urls[0]


def _contact_research_action_requested(action: str | None) -> bool:
    return bool(re.search(
        r"^\s*(?:寻找|查找|找|核验|核实|研究|补充).{0,100}(?:联系人|采购|procurement|purchasing|r&d|负责人)",
        str(action or ""),
        flags=re.I,
    ))


def _linkedin_action_requested(task: dict) -> bool:
    action = str(task.get("action") or "")
    # Historical LinkedIn evidence must never turn a contact-research action into
    # a manual outreach action. The primary verb/intent in action is authoritative.
    if _contact_research_action_requested(action):
        return False
    if not re.search(r"linkedin|领英", action, flags=re.I):
        return False
    return bool(re.search(r"联系|触达|发送|渠道|选择|转介|connect|message", action, flags=re.I))


def _linkedin_note_field(note: str | None, labels: tuple[str, ...]) -> str | None:
    text = str(note or "")
    label_re = "|".join(re.escape(x) for x in labels)
    matches = list(re.finditer(rf"(?:{label_re})\s*[：:]\s*", text, flags=re.I))
    if not matches:
        return None
    body = text[matches[-1].end():].strip()
    stop = re.search(
        r"\n\s*(?:连接邀请备注|通过后消息|建议消息|完整消息|执行方式|安全边界|边界|【|下一节点|动作|执行时间|当前阶段|唯一目标|渠道)\s*[：:]?",
        body,
        flags=re.I,
    )
    if stop:
        body = body[:stop.start()].strip()
    return body or None


def _suggested_linkedin_message(note: str | None) -> str | None:
    return _linkedin_note_field(note, ("通过后消息", "建议消息", "完整消息"))


def _linkedin_connection_note(note: str | None) -> str | None:
    return _linkedin_note_field(note, ("连接邀请备注",))


def _linkedin_execution_context(conn, task: dict) -> dict:
    """Resolve the concrete LinkedIn profile + suggested text for a human task.

    Prefer task-local evidence. If an older task omitted the URL, recover the
    verified profile from the matching CRM contact/profile instead of asking the
    user to hunt for it again.
    """
    action = str(task.get("action") or "")
    note = str(task.get("note") or "")
    profile_md = str(task.get("customer_profile_md") or "")
    linkedin_url = _linkedin_url_from_text(note)

    if not linkedin_url and task.get("customer_id"):
        candidates = []
        for row in conn.execute(
            "SELECT name,role,notes FROM contacts WHERE customer_id=? ORDER BY is_primary DESC,id",
            (task.get("customer_id"),),
        ).fetchall():
            item = dict(row)
            url = _linkedin_url_from_text(item.get("notes"))
            if not url:
                continue
            name = str(item.get("name") or "").strip()
            tokens = [x for x in re.split(r"\s+", name) if len(x) >= 3]
            score = 0
            if name and name.lower() in action.lower():
                score += 20
            score += sum(3 for token in tokens if token.lower() in action.lower())
            if "/in/" in url.lower():
                score += 2
            candidates.append((score, url))
        if candidates:
            candidates.sort(key=lambda x: (-x[0], x[1]))
            linkedin_url = candidates[0][1]

    if not linkedin_url:
        linkedin_url = _linkedin_url_from_text(profile_md)

    website_url = None
    domain = str(task.get("customer_domain") or "").strip()
    if domain:
        website_url = domain if domain.startswith(("http://", "https://")) else f"https://{domain}"
    else:
        official = re.search(
            r"(?:官网|official(?:\s+website|\s+site)?)\s*[^\n]{0,80}?(https?://[^\s<>\]\[()\"']+)",
            profile_md,
            flags=re.I,
        )
        if official:
            candidate = official.group(1).rstrip(".,;:，。；：")
            if "linkedin.com/" not in candidate.lower():
                website_url = candidate

    source_match = re.findall(r"AI文案来源=([^\n；]+)", note, flags=re.I)
    return {
        "linkedin_url": linkedin_url,
        "website_url": website_url,
        "connection_note": _linkedin_connection_note(note),
        "post_accept_message": _suggested_linkedin_message(note),
        "suggested_message": _suggested_linkedin_message(note),
        "message_source": source_match[-1].strip() if source_match else None,
    }


def _hit(text: str, *patterns: str) -> bool:
    return any(re.search(p, text, flags=re.I) for p in patterns)


_STRUCTURED_PLANNER_TYPES = {
    "waiting_reply": "waiting_reply",
    "no_reply_followup": "no_reply_followup",
    "reply_review": "reply_review",
    # P2-06 limited takeover. These remain review-owned internal work; they
    # must not fall back to prose inference or become auto-send tasks.
    "reply_prepare_quote": "reply_prepare_draft",
    "reply_prepare_material": "reply_prepare_draft",
    "bounce_recovery": "bounce_recovery",
    "contact_research": "contact_research",
    "internal_review": "internal_review",
    "low_frequency_review": "low_frequency_review",
    "pause_if_no_reply": "pause_if_no_change",
    "first_touch": "first_touch",
    # These structured types are owned by another worker or require an explicit
    # human gate until a dedicated General Worker executor exists.
    "human_review": "human_only",
    "existing_customer_technical_fit_review": "human_only",
    "lanjing_existing_country_research": "human_only",
    "lanjing_existing_contact_replacement": "human_only",
    "lanjing_existing_entity_check": "human_only",
    "lanjing_existing_product_application_research": "human_only",
    "linkedin_manual": "linkedin_manual",
    "phone_manual": "phone_manual",
    "web_form_manual": "web_form_manual",
    "provider_retry": "human_only",
    "referral_followup": "referral_followup",
    "opportunity_research_company": "opportunity_stage",
    "opportunity_qualify": "opportunity_stage",
    "opportunity_clarify_need": "opportunity_stage",
    "opportunity_wait_reply": "opportunity_stage",
    "opportunity_prepare_quote_sample": "opportunity_stage",
    "opportunity_follow_quote_sample": "opportunity_stage",
    "opportunity_trial_feedback": "opportunity_stage",
    "opportunity_resolve_terms": "opportunity_stage",
    "opportunity_nurture_review": "opportunity_stage",
    "opportunity_explicit_action": "opportunity_stage",
    "opportunity_research_dependency": "opportunity_stage",
    "opportunity_commercial_identity_gate": "human_only",
    "opportunity_contact_followup": "opportunity_stage",
    "transport_attention": "human_only",
}


def _structured_policy(task: dict) -> dict | None:
    if not str(task.get("task_type") or "").strip():
        return None
    snap = TRP.policy_snapshot(task.get("policy_json"))
    if not snap.get("present") or not snap.get("valid"):
        return None
    return snap.get("policy") or {}


def _structured_classification(task: dict) -> dict | None:
    """Adapt a validated P2 Task Rule to the existing P1 planner vocabulary.

    No action/note text is read here. Invalid/unknown structured rules fail
    closed to human_only instead of falling back to prose inference.
    """
    structured_type = str(task.get("task_type") or "").strip().lower()
    if not structured_type:
        return None

    def out(planner_type: str, source: str, reason: str, *, valid: bool) -> dict:
        return {
            "inferred_task_type": planner_type,
            "inference_source": source,
            "inference_confidence": 1.0,
            "inference_rule_version": RULE_VERSION,
            "inference_reason": reason,
            "structured_task_type": structured_type,
            "structured_rule_version": task.get("rule_version"),
            "structured_rule_valid": valid,
        }

    if str(task.get("rule_version") or "") != TRP.TASK_RULE_VERSION:
        return out(
            "human_only",
            "structured:unsupported_rule_version",
            "结构化 Task Rule 版本未知，fail-closed 到人工处理",
            valid=False,
        )

    snap = TRP.policy_snapshot(task.get("policy_json"))
    if not snap.get("present") or not snap.get("valid"):
        return out(
            "human_only",
            "structured:invalid_policy",
            "结构化 policy_json 缺失或非法，禁止回退解析 action/note",
            valid=False,
        )

    policy = snap.get("policy") or {}
    if task.get("requires_approval") is not None:
        try:
            column_approval = bool(int(task.get("requires_approval")))
        except (TypeError, ValueError):
            return out(
                "human_only", "structured:invalid_approval_flag",
                "requires_approval 列非法", valid=False,
            )
        if column_approval != bool(policy.get("requires_approval")):
            return out(
                "human_only", "structured:approval_mismatch",
                "requires_approval 列与 policy_json 不一致", valid=False,
            )

    auto_policy = task.get("auto_policy")
    if auto_policy not in (None, ""):
        try:
            TRP.normalize_action(auto_policy, field="auto_policy")
        except TRP.TaskRulePolicyError:
            return out(
                "human_only", "structured:invalid_auto_policy",
                "auto_policy 不在标准 Action Enum", valid=False,
            )

    planner_type = _STRUCTURED_PLANNER_TYPES.get(structured_type)
    if not planner_type:
        return out(
            "human_only", "structured:unsupported_task_type",
            "结构化 task_type 尚无 General Worker handler", valid=False,
        )
    return out(
        planner_type,
        "structured:task_rule",
        f"使用 {TRP.TASK_RULE_VERSION} 结构化规则，不解析 action/note",
        valid=True,
    )


def classify_task(task: dict) -> dict:
    """Structured-first classifier with deterministic legacy fallback.

    P2 Tasks are validated from task_type/rule_version/policy_json only. Legacy
    Tasks keep the P1 prose classifier until P2.5 migration.
    """
    structured = _structured_classification(task)
    if structured is not None:
        return structured

    text = _task_text(task)
    action_text = str(task.get("action") or "").strip()
    kind = str(task.get("kind") or "").lower()
    is_send = bool(task.get("is_send"))

    def out(task_type: str, confidence: float, source: str, reason: str) -> dict:
        return {
            "inferred_task_type": task_type,
            "inference_source": source,
            "inference_confidence": round(float(confidence), 2),
            "inference_rule_version": RULE_VERSION,
            "inference_reason": reason,
        }

    # Reply review is an action identity, not historical context. Legacy notes
    # often retain phrases such as “客户新回复” after the Task has already been
    # converted into a technical/research dependency; those phrases must not
    # override the current action. New reply Tasks are structured, while legacy
    # reply Tasks use an explicit reply-handling action.
    if _hit(action_text, r"客户新回复", r"处理客户.*回复", r"reply[\s_-]*review"):
        return out("reply_review", 0.99, "rule:reply_review", "当前主动作明确为新回复处理")
    if _hit(text, r"agent停在人工门禁", r"人工门禁", r"needs[_ -]?human"):
        return out("human_only", 0.98, "rule:human_gate", "任务明确处于人工门禁")
    if _hit(text, r"首轮开发", r"首触达", r"首次开发", r"initial[-_ ]?outreach"):
        return out("first_touch", 0.95, "rule:first_touch", "明确为首轮开发")
    if _hit(
        action_text,
        r"按推荐时间.*发(?:送)?邮件", r"按顺序.*发(?:送)?邮件",
        r"按顺序发送.*邮件未回复", r"^(?:发送|发)邮件.*(?:备用渠道|whatsapp)",
    ):
        return out("first_touch", 0.84, "rule:legacy_first_touch", "旧版首轮邮件+备用渠道任务")
    # 主动作优先：note 中的条件分支不得覆盖明确人工渠道/复核/研究动作。
    if (
        not _contact_research_action_requested(action_text)
        and _hit(action_text, r"(?:通过|用|发|联系).*linkedin", r"linkedin.*联系", r"领英.*联系")
    ):
        return out("linkedin_manual", 0.98, "rule:linkedin", "LinkedIn 外联属于人工动作")
    if _hit(
        action_text,
        r"(?:打|拨|通过|用).*电话", r"电话.*(?:确认|联系|询问)",
        r"座机.*(?:确认|联系)", r"\bcall\b.*(?:buyer|purchas|contact)",
        r"待用户电话", r"等待人工电话",
    ) and not _hit(action_text, r"不转.*电话", r"不.*电话"):
        return out("phone_manual", 0.96, "rule:phone", "电话外联属于人工动作")
    if _hit(
        action_text,
        r"(?:通过|用|提交|填写).*(?:官网|网站).{0,12}(?:表单|contact\s*form)",
        r"(?:官网|网站).{0,12}(?:表单|contact\s*form).*(?:联系|提交|填写)",
        r"web\s*form.*(?:submit|contact)", r"contact\s*form.*(?:submit|contact)",
    ):
        return out("web_form_manual", 0.96, "rule:web_form", "官网联系表单属于人工外部动作")
    if _hit(
        action_text,
        r"内部复核", r"内部检查", r"复核是否",
        r"(?:核实|核对).*(?:项目|采购项|沟通证据|收发证据|邮件年份|历史邮件|往来记录)",
    ):
        return out("internal_review", 0.94, "rule:internal_review", "主动作明确为内部复核")
    if _hit(
        action_text,
        r"(?:取得|获取|核对|核实|确认|整理|复核).*(?:规格对照|规格等效|原始.{0,12}报告|测试报告|技术证据|UL[- ]?94|供应牌号|测试数据)",
        r"(?:规格对照|规格等效|原始.{0,12}报告|测试报告|技术证据|UL[- ]?94).*(?:取得|获取|核对|核实|确认|整理|复核)",
    ):
        return out("internal_review", 0.96, "rule:technical_evidence_review", "主动作明确为内部技术证据/规格核验")
    if _hit(action_text, r"^\s*(?:检查|处理|恢复)?\s*退信", r"^\s*bounce\b"):
        return out("bounce_recovery", 0.96, "rule:bounce", "主动作明确为退信恢复处理")
    if _contact_research_action_requested(action_text) or _hit(
        action_text,
        r"^\s*(?:继续)?寻找.*联系人", r"^\s*找.*联系人",
        r"^\s*核验.*联系人", r"^\s*补充.*联系人",
        r"^\s*查找.*(?:联系人|采购|负责人)",
        r"^\s*核实.*(?:身份|官方渠道|采购团队|采购部门|负责部门|具体法人)",
        r"^\s*重试只读核验.*(?:whatsapp|官网)",
    ):
        return out("contact_research", 0.94, "rule:contact_research", "主动作明确需要联系人研究/核验")
    if _hit(action_text, r"低频复核", r"低频检查", r"低频.*维护", r"low[_ -]?frequency"):
        return out("low_frequency_review", 0.95, "rule:low_frequency", "主动作明确为低频复核")
    if _hit(action_text, r"暂停.*无变化", r"无新.*则.*暂停", r"无变化.*暂停", r"安静收尾"):
        return out("pause_if_no_change", 0.92, "rule:pause_if_no_change", "主动作明确为无变化后暂停/收尾")
    if _hit(text, r"若无回复", r"如无回复", r"无回复则", r"未回复.*跟进"):
        return out("no_reply_followup", 0.96, "rule:no_reply", "明确包含无回复分支")
    if _hit(text, r"低频复核", r"低频检查", r"低频.*维护", r"low[_ -]?frequency"):
        return out("low_frequency_review", 0.95, "rule:low_frequency", "明确为低频复核")
    if _hit(text, r"暂停.*无变化", r"无新.*则.*暂停", r"无变化.*暂停", r"安静收尾"):
        return out("pause_if_no_change", 0.92, "rule:pause_if_no_change", "明确为无变化后暂停/收尾")
    if _hit(
        text,
        r"寻找.*联系人", r"找.*联系人", r"核验.*联系人", r"补充.*联系人",
        r"采购负责人", r"采购联系人", r"r&d.*联系人", r"联系人研究",
        r"核实.*(?:身份|官方渠道|采购团队|采购部门|负责部门|具体法人)",
    ):
        return out("contact_research", 0.92, "rule:contact_research", "明确需要联系人研究/核验")
    if _hit(
        text,
        r"内部复核", r"内部检查", r"复核是否", r"复核.*证据",
        r"(?:核实|核对).*(?:项目|采购项|沟通证据|收发证据|邮件年份|历史邮件|往来记录)",
    ):
        return out("internal_review", 0.90, "rule:internal_review", "明确为内部复核")
    if _hit(
        text,
        r"等待.*回复", r"观察.*回复", r"检查.*回复", r"复核.*回复",
        r"check.*repl", r"waiting[_ -]?reply",
    ) or kind == "waiting":
        return out("waiting_reply", 0.82, "rule:waiting_reply", "等待/检查客户回复")
    if _hit(
        action_text,
        r"^(?:处理|确认|决定|审核|准备).*(?:报价|付款|payment|样品|sample|合同)",
        r"^(?:报价|付款|样品|合同)", r"技术资料人工", r"签字", r"盖章",
    ):
        return out("human_only", 0.90, "rule:commercial_human", "明确需要人工商业/技术决策")
    if is_send or kind == "follow_up":
        return out("no_reply_followup", 0.68, "rule:legacy_followup", "旧发送/跟进任务，缺少更明确语义")
    if _hit(text, r"联系人", r"负责人"):
        return out("contact_research", 0.66, "rule:weak_contact", "包含联系人语义但动作不够明确")
    return out("human_only", 0.40, "rule:unclassified", "无法安全识别旧任务类型")


def _approval_gate_snapshot(conn, task_id: str) -> dict | None:
    rows = []
    for channel, table in (("email", "email_outbox"), ("whatsapp", "whatsapp_outbox")):
        for row in conn.execute(
            f"""SELECT id,status,approval_status,approved_at,created_at,updated_at
                FROM {table}
                WHERE task_id=? AND status NOT IN ('sent','cancelled')
                  AND COALESCE(approval_status,'') IN ('awaiting_approval','approved')
                ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
            (task_id,),
        ).fetchall():
            rows.append({"channel": channel, **dict(row)})
    if not rows:
        return None
    if len(rows) > 1:
        return {
            "state": "conflict_multiple_active_outboxes",
            "items": rows,
        }
    row = rows[0]
    status = str(row.get("status") or "")
    approval = str(row.get("approval_status") or "")
    if approval == "awaiting_approval":
        state = "awaiting_approval"
    elif status in {"scheduled", "sending", "awaiting_confirmation"}:
        state = "in_external_dispatch"
    elif status in {"failed", "missed"}:
        state = "dispatch_attention"
    else:
        state = "approved_waiting_dispatch"
    return {
        "state": state,
        "channel": row["channel"],
        "outbox_id": row["id"],
        "outbox_status": status,
        "approval_status": approval,
        "approved_at": row.get("approved_at"),
    }


def _has_pending_approval(conn, task_id: str) -> bool:
    return _approval_gate_snapshot(conn, task_id) is not None


def _is_cadence_task(task: dict) -> bool:
    return "customer-cadence-v2" in str(task.get("note") or "")


_CADENCE_HISTORY_RE = re.compile(
    r"最近外发：(?P<last>20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)；"
    r"已记录外发\s*(?P<count>\d+)\s*次"
)


def _retire_superseded_cadence_task(
    conn, task: dict, *, worker_id: str, run_id: str,
) -> dict | None:
    """Close a cadence node whose evidence snapshot predates a newer real send.

    Reconcile and transport result sync may overlap by seconds. A cadence task can
    therefore be materialized from the old outbound snapshot just as a newly approved
    email becomes ``sent``. Before any Provider call, compare the task's embedded
    snapshot with authoritative transport history. A newer real outbound makes the
    task obsolete; close it and rebuild the next cadence node from current evidence.
    """
    if not _is_cadence_task(task):
        return None
    match = _CADENCE_HISTORY_RE.search(str(task.get("note") or ""))
    if not match:
        return None
    history = CCS._outbound_history(conn, str(task.get("customer_id") or ""))
    if not history:
        return None
    recorded_count = int(match.group("count"))
    recorded_last = _dt(match.group("last"))
    actual_count = int(history.get("count") or 0)
    actual_last = _dt(history.get("last_at"))
    if actual_count <= recorded_count and (
        not actual_last or not recorded_last or actual_last <= recorded_last
    ):
        return None
    if not _safe_mark_task_done(
        conn, task, worker_id=worker_id, run_id=run_id,
        reason=(
            "周期任务依据已被新的真实外发取代；Provider 调用前自动关闭旧节点并按最新发送历史重建"
        ),
    ):
        raise RuntimeError("cadence_task_changed_during_superseded_close")
    # Use the stage already superseded by a real outbound as a lower bound;
    # otherwise workday/timezone rounding can regenerate that same step.
    old_note=str(task.get("note") or "")
    consumed_index=next((stage["index"] for stage in CCS.STAGES
                         if stage["label"] in old_note),0)
    successor = CCS.ensure_customer_task(
        conn,
        str(task.get("customer_id") or ""),
        as_of=_now(),
        actor="task_worker",
        source_task_id=str(task.get("id") or ""),
        min_stage_index=min(4,consumed_index+1) if consumed_index else 1,
    )
    return {
        "executed": False,
        "internal_fix_executed": True,
        "action": "cadence_superseded_by_new_outbound",
        "actual_outbound_count": actual_count,
        "actual_last_outbound": history.get("last_at"),
        "next_task_id": successor.get("task_id") if successor.get("created") else None,
        "next_due_date": successor.get("due_date") if successor.get("created") else None,
        "next_stage": successor.get("stage") if successor.get("created") else None,
        "successor_reason": None if successor.get("created") else successor.get("reason"),
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _queue_bucket(conn, task: dict, classification: dict, now: datetime.datetime) -> str:
    if _has_pending_approval(conn, task["id"]):
        return "awaiting_approval"

    recovery_gate = TGS.current_gate(conn, task["id"])
    recovery_state = str(((recovery_gate or {}).get("recovery") or {}).get("state") or "")
    dedicated_gate_recovery = bool(
        recovery_gate
        and (
            str(recovery_gate.get("gate_source") or "").startswith("agent_initial")
            or "agent_source=prospect:" in str(task.get("note") or "")
        )
    )
    if dedicated_gate_recovery and recovery_state in {"scheduled", "due"}:
        # Prospect first-touch Gate Recovery is owned by the dedicated executor,
        # not by the General Task Worker or user-human lane.
        return "auto_future"

    customer_status = str(task.get("customer_status") or "").lower()
    if any(x in customer_status for x in ("暂停", "停止联系", "do_not_contact", "stopped")):
        return "paused"

    lease_until = _dt(task.get("lease_until"))
    if (
        str(task.get("processing_state") or "") == "claimed"
        and lease_until and lease_until > now
    ):
        return "blocked"
    if (
        not str(task.get("task_type") or "").strip()
        and _hit(_task_text(task), r"agent停在人工门禁", r"人工门禁")
    ):
        return "blocked"
    state = str(task.get("processing_state") or "")
    if state == "loop_frozen":
        return "blocked"
    if state == "awaiting_capacity":
        # No repeated generation while the approval queue is full. Once a
        # slot becomes available, the normal due-task lane may claim again.
        policy = _structured_policy(task) or {}
        channel = str(policy.get("channel") or "email").lower()
        if channel not in {"email", "whatsapp"}:
            channel = "email"
        if not ABS.check(conn, channel,customer_id=task["customer_id"]).get("allowed"):
            return "auto_future"
    if state == "deferred":
        release_at = _dt(task.get("next_worker_at"))
        if not release_at:
            return "blocked"
        if release_at > now:
            return "auto_future"
    if state == "needs_human":
        task_type = str(classification.get("inferred_task_type") or "")
        if task_type == "bounce_recovery":
            resume = _bounce_recovery_resume_evidence(conn, task)
            if not resume.get("ready"):
                return "needs_human"
        elif not (
            task_type == "linkedin_manual"
            and _linkedin_action_requested(task)
            and not LOS.task_note_ready(task)
        ):
            # Human gates are terminal for the automatic queue unless there is
            # an explicit, typed automatic recovery lane. Merely mentioning a
            # LinkedIn URL in a waiting/no-reply task must never re-open it.
            return "needs_human"
    if _linkedin_action_requested(task) and not LOS.task_note_ready(task):
        retry_at = _dt(task.get("next_worker_at"))
        if retry_at and retry_at > now:
            return "auto_future"
        return "auto_due"
    if _is_cadence_task(task) or "【跟进Provider内容重试】" in str(task.get("note") or ""):
        retry_at = _dt(task.get("next_worker_at"))
        if retry_at and retry_at > now:
            return "auto_future"
    task_type = classification["inferred_task_type"]
    confidence = float(classification["inference_confidence"])
    due = _dt(task.get("due_date"))
    if due and due < now - datetime.timedelta(days=STALE_DAYS):
        return "stale"
    if task_type in MANUAL_TYPES and confidence >= 0.6:
        if due and due > now:
            return "auto_future"
        return "needs_human"
    if task_type not in SUPPORTED_AUTO_TYPES or confidence < 0.6:
        return "unsupported"
    if due and due > now:
        return "auto_future"
    return "auto_due"


def _would_action(task_type: str) -> str:
    return {
        "waiting_reply": "would_check_reply_bounce_then_branch",
        "no_reply_followup": "would_check_reply_bounce_then_followup_policy",
        "reply_review": "would_load_reply_context",
        "bounce_recovery": "would_load_bounce_and_contact_context",
        "contact_research": "would_research_contact",
        "internal_review": "would_compare_for_changes",
        "low_frequency_review": "would_review_low_frequency_state",
        "pause_if_no_change": "would_check_changes_then_pause",
        "first_touch": "would_prepare_first_touch_only_after_preflight",
        "referral_followup": "would_prepare_referral_draft_only_after_preflight",
        "opportunity_stage": "would_execute_opportunity_stage_workflow",
        "human_only": "would_require_human",
        "linkedin_manual": "would_require_linkedin_manual",
        "phone_manual": "would_require_phone_manual",
    }.get(task_type, "would_not_execute")


def _load_open_tasks(conn) -> list[dict]:
    rows = conn.execute(
        """SELECT t.*,c.name AS customer_name,c.status AS customer_status,
                  c.domain AS customer_domain,c.profile_md AS customer_profile_md,
                  c.notes AS customer_notes,c.last_touch_at,c.first_touch_at,
                  c.updated_at AS customer_updated_at
           FROM tasks t
           JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open'
             AND IFNULL(t.task_type,'')<>'lanjing_pool_research'
             AND IFNULL(t.task_type,'')<>'prospect_post_promotion_v3'
             AND IFNULL(t.task_type,'')<>'lanjing_development_activate'
             AND IFNULL(t.task_type,'')<>'lanjing_development_followup'
             AND NOT (t.task_type='first_touch'
                 AND IFNULL(t.note,'') LIKE '洛可历史有效回复/转介优先开发%'
                 AND EXISTS (
                 SELECT 1 FROM email_outbox eo WHERE eo.task_id=t.id
                   AND eo.status IN ('draft','awaiting_approval','approved','scheduled','sending')
                 ))
           ORDER BY CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END,
                    t.due_date,t.priority,t.id"""
    ).fetchall()
    out = []
    for row in rows:
        task = dict(row)
        task["opportunity_context"] = OPS.task_opportunity_context(
            conn, task.get("opportunity_id"), customer_id=task.get("customer_id")
        )
        out.append(task)
    return out


def classification_audit_snapshot(*, conn=None, limit: int = 500) -> dict:
    """Read-only comparison between persisted classifier audit and current rules."""
    own = conn is None
    conn = conn or get_conn()
    try:
        items = []
        counts = {"ok": 0, "missing": 0, "stale": 0, "mismatch": 0}
        for task in _load_open_tasks(conn):
            current = classify_task(task)
            persisted = {
                "inferred_task_type": task.get("inferred_task_type"),
                "inference_source": task.get("inference_source"),
                "inference_confidence": task.get("inference_confidence"),
                "inference_rule_version": task.get("inference_rule_version"),
            }
            missing = any(
                persisted.get(k) in (None, "")
                for k in (
                    "inferred_task_type",
                    "inference_source",
                    "inference_confidence",
                    "inference_rule_version",
                )
            )
            stale = (
                not missing
                and str(persisted.get("inference_rule_version") or "")
                != str(current.get("inference_rule_version") or RULE_VERSION)
            )
            mismatch = (
                not missing
                and (
                    str(persisted.get("inferred_task_type") or "")
                    != str(current.get("inferred_task_type") or "")
                    or str(persisted.get("inference_source") or "")
                    != str(current.get("inference_source") or "")
                    or round(float(persisted.get("inference_confidence") or 0), 2)
                    != round(float(current.get("inference_confidence") or 0), 2)
                )
            )
            state = (
                "missing"
                if missing
                else ("stale" if stale else ("mismatch" if mismatch else "ok"))
            )
            counts[state] += 1
            if state != "ok":
                items.append({
                    "task_id": task["id"],
                    "customer_id": task["customer_id"],
                    "customer_name": task.get("customer_name"),
                    "action": task.get("action"),
                    "state": state,
                    "persisted": persisted,
                    "current": {
                        "inferred_task_type": current.get("inferred_task_type"),
                        "inference_source": current.get("inference_source"),
                        "inference_confidence": current.get("inference_confidence"),
                        "inference_rule_version": (
                            current.get("inference_rule_version") or RULE_VERSION
                        ),
                    },
                })
        return {
            "version": RULE_VERSION,
            "read_only": True,
            "total_open": sum(counts.values()),
            "counts": counts,
            "complete": counts["missing"] == 0
            and counts["stale"] == 0
            and counts["mismatch"] == 0,
            "items": items[: max(0, min(int(limit), 2000))],
        }
    finally:
        if own:
            conn.close()


def sync_classification_audit(*, conn=None, limit: int = 1000) -> dict:
    """Persist deterministic classifier metadata only; never touch business timestamps/state."""
    own = conn is None
    conn = conn or get_conn()
    try:
        changed = []
        scanned = 0
        for task in _load_open_tasks(conn):
            if scanned >= max(0, min(int(limit), 5000)):
                break
            scanned += 1
            current = classify_task(task)
            desired = (
                current.get("inferred_task_type"),
                current.get("inference_source"),
                round(float(current.get("inference_confidence") or 0), 2),
                current.get("inference_rule_version") or RULE_VERSION,
            )
            existing = (
                task.get("inferred_task_type"),
                task.get("inference_source"),
                (
                    round(float(task.get("inference_confidence") or 0), 2)
                    if task.get("inference_confidence") is not None else None
                ),
                task.get("inference_rule_version"),
            )
            if existing == desired:
                continue
            conn.execute(
                """UPDATE tasks SET
                     inferred_task_type=?,
                     inference_source=?,
                     inference_confidence=?,
                     inference_rule_version=?
                   WHERE id=? AND status='open'""",
                (*desired, task["id"]),
            )
            changed.append({
                "task_id": task["id"],
                "before": existing,
                "after": desired,
            })
        if own:
            conn.commit()
        return {
            "version": RULE_VERSION,
            "scanned": scanned,
            "changed": len(changed),
            "changed_task_ids": [x["task_id"] for x in changed],
            "business_fields_touched": False,
        }
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def _one(conn, sql: str, args: tuple = ()) -> dict | None:
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row else None


def _many(conn, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _time_of(row: dict | None, *fields: str) -> datetime.datetime | None:
    if not row:
        return None
    for field in fields:
        value = _dt(row.get(field))
        if value:
            return value
    return None


def _max_time(*values: datetime.datetime | None) -> datetime.datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _source_refs(task: dict) -> dict:
    # Structured provenance is authoritative.  Legacy tasks may only have prose
    # markers, so retain those as a fallback instead of discarding old history.
    note = str(task.get("note") or "")
    event_match = re.search(
        r"来源事件\s*[:：]\s*(EVT-[A-Z0-9-]+)", note, flags=re.I
    )
    task_match = re.search(
        r"来源待办\s*[:：]\s*(TSK-[A-Z0-9-]+)", note, flags=re.I
    )
    return {
        "source_event_id": (
            str(task.get("source_event_id") or "").strip()
            or (event_match.group(1) if event_match else None)
        ),
        "source_task_id": (
            str(task.get("source_task_id") or "").strip()
            or (task_match.group(1) if task_match else None)
        ),
    }


def _normalized_task_action(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).lower()


def _task_trigger_fingerprint(task: dict) -> str | None:
    """Return only reliable task-trigger provenance; never infer from prose."""
    note = str(task.get("note") or "")
    refs = _source_refs(task)
    anchors: list[tuple[str, str]] = []
    for kind, value in (
        ("event", task.get("event_id")),
        ("sent_event", task.get("sent_event_id")),
        ("source_event", refs.get("source_event_id")),
        ("source_task", refs.get("source_task_id")),
    ):
        value = str(value or "").strip()
        if value:
            anchors.append((kind, value))
    marker_patterns = (
        ("agent_source", r"(?m)^agent_source=([^\s]+)\s*$"),
        ("agent_opportunity", r"(?m)^agent_opportunity=([^\s]+)\s*$"),
        ("source_bounce", r"来源退信\s*[:：]\s*([A-Z]+-[A-Z0-9-]+)"),
    )
    for kind, pattern in marker_patterns:
        match = re.search(pattern, note, flags=re.I)
        if match:
            anchors.append((kind, match.group(1)))
    if not anchors:
        return None
    return "|".join(
        f"{kind}:{value}"
        for kind, value in sorted(set(anchors))
    )


def duplicate_task_snapshot(*, conn=None, limit: int = 100) -> dict:
    """Read-only strict duplicate detector used by P1.9.1.

    A duplicate requires same customer + normalized action + exact reliable
    trigger fingerprint. Legacy tasks without provenance are never auto-labeled.
    """
    own = conn is None
    conn = conn or get_conn()
    try:
        rows = [
            dict(r) for r in conn.execute(
                """SELECT t.*,c.name AS customer_name
                   FROM tasks t JOIN customers c ON c.id=t.customer_id
                   WHERE t.status='open'
                   ORDER BY t.customer_id,t.created_at,t.updated_at,t.id"""
            ).fetchall()
        ]
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        unanchored = 0
        for task in rows:
            fingerprint = _task_trigger_fingerprint(task)
            if not fingerprint:
                unanchored += 1
                continue
            key = (
                str(task["customer_id"]),
                _normalized_task_action(task.get("action")),
                fingerprint,
            )
            grouped.setdefault(key, []).append(task)

        groups = []
        for (customer_id, normalized_action, fingerprint), tasks in grouped.items():
            if len(tasks) < 2:
                continue
            ordered = sorted(
                tasks,
                key=lambda t: (
                    str(t.get("created_at") or ""),
                    str(t.get("updated_at") or ""),
                    str(t.get("id") or ""),
                ),
            )
            keeper = ordered[-1]
            duplicates = ordered[:-1]
            groups.append({
                "customer_id": customer_id,
                "customer_name": keeper.get("customer_name"),
                "normalized_action": normalized_action,
                "trigger_fingerprint": fingerprint,
                "keep_task_id": keeper["id"],
                "duplicate_task_ids": [t["id"] for t in duplicates],
                "tasks": [{
                    "id": t["id"],
                    "action": t.get("action"),
                    "due_date": t.get("due_date"),
                    "kind": t.get("kind"),
                    "is_send": bool(t.get("is_send")),
                    "created_at": t.get("created_at"),
                    "updated_at": t.get("updated_at"),
                    "event_id": t.get("event_id"),
                    "sent_event_id": t.get("sent_event_id"),
                } for t in ordered],
            })
        groups.sort(
            key=lambda g: (
                str(g.get("customer_name") or ""),
                g["normalized_action"],
                g["trigger_fingerprint"],
            )
        )
        if limit > 0:
            groups = groups[: min(int(limit), 1000)]
        return {
            "strict": True,
            "total_open": len(rows),
            "unanchored_open": unanchored,
            "duplicate_group_count": len(groups),
            "duplicate_task_count": sum(
                len(g["duplicate_task_ids"]) for g in groups
            ),
            "groups": groups,
        }
    finally:
        if own:
            conn.close()


def close_strict_duplicate_tasks(conn, *, run_id: str) -> dict:
    """Close only stale members of strict duplicate groups.

    This never touches a Task with an active Email/WhatsApp outbox or a live
    claim/lease. Every candidate is revalidated immediately before mutation.
    """
    snap = duplicate_task_snapshot(conn=conn, limit=1000)
    now_dt = _now()
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    closed = []
    skipped = []

    for group in snap["groups"]:
        keeper = _one(conn, "SELECT * FROM tasks WHERE id=?", (group["keep_task_id"],))
        if (
            not keeper
            or keeper.get("status") != "open"
            or _normalized_task_action(keeper.get("action")) != group["normalized_action"]
            or _task_trigger_fingerprint(keeper) != group["trigger_fingerprint"]
        ):
            skipped.extend({
                "task_id": tid,
                "reason": "keeper_changed",
                "keep_task_id": group["keep_task_id"],
            } for tid in group["duplicate_task_ids"])
            continue

        for task_id in group["duplicate_task_ids"]:
            task = _one(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
            if (
                not task
                or task.get("status") != "open"
                or task.get("customer_id") != group["customer_id"]
                or _normalized_task_action(task.get("action")) != group["normalized_action"]
                or _task_trigger_fingerprint(task) != group["trigger_fingerprint"]
            ):
                skipped.append({
                    "task_id": task_id,
                    "reason": "duplicate_changed",
                    "keep_task_id": group["keep_task_id"],
                })
                continue

            gate = _approval_gate_snapshot(conn, task_id)
            if gate:
                skipped.append({
                    "task_id": task_id,
                    "reason": "active_outbox_gate",
                    "keep_task_id": group["keep_task_id"],
                    "approval_gate": gate,
                })
                continue

            lease_until = _dt(task.get("lease_until"))
            if (
                str(task.get("processing_state") or "") == "claimed"
                and lease_until
                and lease_until > now_dt
            ):
                skipped.append({
                    "task_id": task_id,
                    "reason": "active_lease",
                    "keep_task_id": group["keep_task_id"],
                })
                continue

            cur = conn.execute(
                """UPDATE tasks
                   SET status='done',done_at=?,processing_state='done',
                       claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                       last_run_id=?,last_worker_at=?,updated_at=?
                   WHERE id=? AND status='open'""",
                (now, run_id, now, now, task_id),
            )
            if cur.rowcount != 1:
                skipped.append({
                    "task_id": task_id,
                    "reason": "concurrent_change",
                    "keep_task_id": group["keep_task_id"],
                })
                continue
            SV.log_change(
                conn, "tasks", task_id, "status", "open", "done",
                reason=(
                    "General Task Worker：严格重复待办自动收口；"
                    f"保留更新待办 {group['keep_task_id']}；"
                    f"trigger={group['trigger_fingerprint']}"
                ),
                actor="task_worker",
            )
            closed.append({
                "task_id": task_id,
                "keep_task_id": group["keep_task_id"],
                "trigger_fingerprint": group["trigger_fingerprint"],
            })

    return {
        "detected_groups": snap["duplicate_group_count"],
        "closed_count": len(closed),
        "skipped_count": len(skipped),
        "closed": closed,
        "skipped": skipped,
    }


def _accepted_contact_for_task(task: dict, context: dict) -> dict | None:
    """Return a verified contact that actually satisfies the research target."""
    text = " ".join([
        str(task.get("action") or ""),
        str(task.get("note") or ""),
    ]).lower()
    wants_procurement = bool(re.search(
        r"采购|purchas|procure|sourcing|scm|supply\s*chain|acquisti|tedarik",
        text,
        flags=re.I,
    ))
    wants_rd = bool(re.search(
        r"r&d|研发|技术|technical|research|formulation|development",
        text,
        flags=re.I,
    ))
    accepted = []
    for contact in context.get("contacts") or []:
        if (
            not contact.get("verified_at")
            or str(contact.get("verify_result") or "") != "通过"
            or bool(contact.get("is_do_not_send"))
        ):
            continue
        usable = any(
            str(contact.get(field) or "").strip()
            for field in ("email", "whatsapp", "phone")
        )
        if not usable:
            continue
        role_class = str(contact.get("role_class") or "")
        if wants_procurement and role_class != "采购":
            continue
        if wants_rd and role_class != "R&D":
            continue
        if not wants_procurement and not wants_rd and role_class not in {
            "采购", "R&D", "老板",
        }:
            continue
        accepted.append(contact)
    if not accepted:
        return None
    accepted.sort(
        key=lambda c: (
            0 if c.get("is_primary") else 1,
            0 if str(c.get("role_class") or "") == "采购" else 1,
            str(c.get("id") or ""),
        )
    )
    return accepted[0]


def _permanent_bounce_for_task(task: dict, context: dict) -> dict | None:
    """Return a reliable permanent bounce only for pure bounce-check tasks."""
    action = str(task.get("action") or "")
    if not re.search(r"(?:检查|确认|复核).{0,12}退信|退信.{0,12}(?:检查|确认|复核)", action):
        return None
    if re.search(
        r"恢复|替代|寻找|查找|备用|重试|发送|转介|联系人|follow.?up|recover",
        action,
        flags=re.I,
    ):
        return None
    bounce = context.get("task_bounce") or context.get("latest_bounce")
    if not bounce:
        return None
    if str(bounce.get("match_status") or "") not in {"applied", "contact_only"}:
        return None
    action_value = str(bounce.get("action") or "").lower()
    status_code = str(bounce.get("status_code") or "").strip()
    if action_value != "failed" or not status_code.startswith("5"):
        return None
    return bounce


def _linked_sent_outbox(conn, task_id: str) -> dict | None:
    email = _one(
        conn,
        """SELECT id,'email' AS channel,status,approval_status,sent_at AS sent_at
           FROM email_outbox
           WHERE task_id=? AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
           ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (task_id,),
    )
    if email:
        return email
    return _one(
        conn,
        """SELECT id,'whatsapp' AS channel,status,approval_status,
                  COALESCE(executed_at,updated_at,created_at) AS sent_at
           FROM whatsapp_outbox
           WHERE task_id=?
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)
           ORDER BY COALESCE(executed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (task_id,),
    )


def _looks_like_approval_wait_task(task: dict) -> bool:
    if str(task.get("processing_state") or "") == "awaiting_approval":
        return True
    text = " ".join([
        str(task.get("action") or ""),
        str(task.get("note") or ""),
    ])
    return bool(re.search(r"等待审批|待审批|审批结果|审批后", text))


def _fulfilled_task_guard(task: dict) -> dict:
    """Fields that must remain unchanged between detection and Safe Write."""
    return {
        key: task.get(key)
        for key in (
            "customer_id", "action", "note", "kind", "due_date", "is_send",
            "processing_state", "event_id", "sent_event_id", "updated_at",
        )
    }


def _referral_contact_sent_evidence(conn, task: dict) -> dict | None:
    """Return real transport evidence when the referred contact was already reached.

    Referral Tasks may be materialized after an approved/manual outreach already
    happened on another Task. Fulfillment follows contact identity, not task_id.
    """
    referral = conn.execute(
        """SELECT id,contact_id FROM referral_detection
           WHERE task_id=? AND contact_id IS NOT NULL
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (task["id"],),
    ).fetchone()
    if not referral:
        return None
    contact_id = str(referral["contact_id"] or "").strip()
    if not contact_id:
        return None
    email = conn.execute(
        """SELECT id,task_id,status,sent_at,updated_at
           FROM email_outbox
           WHERE customer_id=? AND contact_id=?
             AND status IN ('sent','sent_archive_failed')
           ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (task["customer_id"], contact_id),
    ).fetchone()
    wa = conn.execute(
        """SELECT id,task_id,status,executed_at,updated_at,sent_event_id
           FROM whatsapp_outbox
           WHERE customer_id=? AND contact_id=? AND status='sent'
           ORDER BY COALESCE(executed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (task["customer_id"], contact_id),
    ).fetchone()
    candidates = []
    if email:
        row = dict(email)
        candidates.append({
            "channel":"email", "outbox_id":row.get("id"),
            "source_task_id":row.get("task_id"),
            "sent_at":row.get("sent_at") or row.get("updated_at"),
            "sent_event_id":None,
        })
    if wa:
        row = dict(wa)
        candidates.append({
            "channel":"whatsapp", "outbox_id":row.get("id"),
            "source_task_id":row.get("task_id"),
            "sent_at":row.get("executed_at") or row.get("updated_at"),
            "sent_event_id":row.get("sent_event_id"),
        })
    if not candidates:
        return None
    candidates.sort(key=lambda x: str(x.get("sent_at") or ""), reverse=True)
    return {
        "referral_detection_id": referral["id"],
        "contact_id": contact_id,
        **candidates[0],
    }


def _fulfilled_task_match(conn, task: dict) -> dict | None:
    """Recompute the deterministic fulfilled reason and its exact evidence."""
    classification = classify_task(task)
    context = load_task_context(conn, task["id"])
    facts = evaluate_task_facts(context, classification)
    reason = None
    evidence = {}

    if classification["inferred_task_type"] == "referral_followup":
        sent_referral = _referral_contact_sent_evidence(conn, task)
        if sent_referral:
            reason = "referral_contact_already_reached"
            evidence = sent_referral

    if reason is None and (
        classification["inferred_task_type"]
        in {"waiting_reply", "no_reply_followup"}
        and facts.get("reply_exists")
    ):
        reason = "waiting_condition_satisfied_by_reply"
        evidence = {
            "reply_event_id": (context.get("latest_reply_event") or {}).get("id"),
            "inbound_email_id": (context.get("latest_inbound_email") or {}).get("id"),
            "inbound_whatsapp_id": (context.get("latest_inbound_whatsapp") or {}).get("id"),
        }
    elif classification["inferred_task_type"] == "contact_research":
        accepted = _accepted_contact_for_task(task, context)
        if accepted:
            reason = "contact_research_satisfied"
            evidence = {
                "contact_id": accepted.get("id"),
                "role_class": accepted.get("role_class"),
                "verify_result": accepted.get("verify_result"),
                "verified_at": accepted.get("verified_at"),
            }
    if reason is None:
        bounce = _permanent_bounce_for_task(task, context)
        if bounce:
            reason = "bounce_check_satisfied_permanent"
            evidence = {
                "bounce_id": bounce.get("id"),
                "status_code": bounce.get("status_code"),
                "recipient": bounce.get("recipient"),
                "event_id": bounce.get("event_id"),
            }
    if reason is None and _looks_like_approval_wait_task(task):
        sent = _linked_sent_outbox(conn, task["id"])
        if sent:
            reason = "approval_wait_satisfied_by_sent_outbox"
            evidence = {
                "outbox_id": sent.get("id"),
                "channel": sent.get("channel"),
                "status": sent.get("status"),
                "sent_at": sent.get("sent_at"),
            }

    if not reason:
        return None
    return {
        "inferred_task_type": classification["inferred_task_type"],
        "reason": reason,
        "evidence": evidence,
    }


def fulfilled_task_snapshot(*, conn=None, limit: int = 100) -> dict:
    """Read-only detector for P1.9.2 already-satisfied open Tasks."""
    own = conn is None
    conn = conn or get_conn()
    try:
        tasks = _load_open_tasks(conn)
        items = []
        for task in tasks:
            match = _fulfilled_task_match(conn, task)
            if match:
                items.append({
                    "task_id": task["id"],
                    "customer_id": task["customer_id"],
                    "customer_name": task.get("customer_name"),
                    "action": task.get("action"),
                    "kind": task.get("kind"),
                    "due_date": task.get("due_date"),
                    "inferred_task_type": match["inferred_task_type"],
                    "reason": match["reason"],
                    "evidence": match["evidence"],
                    "task_guard": _fulfilled_task_guard(task),
                })

        if limit > 0:
            items = items[: min(int(limit), 1000)]
        counts: dict[str, int] = {}
        for item in items:
            counts[item["reason"]] = counts.get(item["reason"], 0) + 1
        return {
            "total_open": len(tasks),
            "fulfilled_count": len(items),
            "reason_counts": counts,
            "items": items,
        }
    finally:
        if own:
            conn.close()


def _fulfilled_close_reason(item: dict) -> str:
    evidence = item.get("evidence") or {}
    reason = item.get("reason")
    if reason == "waiting_condition_satisfied_by_reply":
        ref = (
            evidence.get("reply_event_id")
            or evidence.get("inbound_email_id")
            or evidence.get("inbound_whatsapp_id")
            or "已确认回复证据"
        )
        detail = f"真实客户回复 {ref}"
    elif reason == "contact_research_satisfied":
        detail = (
            f"已找到并核验联系人 {evidence.get('contact_id') or '-'}"
            f"（{evidence.get('role_class') or '目标角色'}）"
        )
    elif reason == "bounce_check_satisfied_permanent":
        detail = (
            f"已确认永久退信 {evidence.get('bounce_id') or '-'}"
            f"（{evidence.get('status_code') or '5.x'}）"
        )
    elif reason == "referral_contact_already_reached":
        detail = (
            f"转介绍联系人 {evidence.get('contact_id') or '-'} 已由真实 "
            f"{evidence.get('channel') or 'channel'} Outbox "
            f"{evidence.get('outbox_id') or '-'} 完成首次触达"
        )
    elif reason == "approval_wait_satisfied_by_sent_outbox":
        detail = (
            f"关联 {evidence.get('channel') or 'channel'} Outbox "
            f"{evidence.get('outbox_id') or '-'} 已真实发送"
        )
    else:
        detail = str(reason or "deterministic evidence satisfied")
    return f"General Task Worker：条件已满足自动收口；{detail}；判定={reason}"


def close_fulfilled_tasks(conn, *, run_id: str) -> dict:
    """Close only Tasks whose fulfilled reason survives write-time revalidation."""
    snap = fulfilled_task_snapshot(conn=conn, limit=1000)
    now_dt = _now()
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    closed = []
    skipped = []

    for candidate in snap["items"]:
        task_id = candidate["task_id"]
        task = _one(conn, "SELECT * FROM tasks WHERE id=?", (task_id,))
        if not task or task.get("status") != "open":
            skipped.append({"task_id": task_id, "reason": "task_no_longer_open"})
            continue
        if task.get("customer_id") != candidate.get("customer_id"):
            skipped.append({"task_id": task_id, "reason": "task_changed"})
            continue

        gate = _approval_gate_snapshot(conn, task_id)
        if gate:
            skipped.append({
                "task_id": task_id,
                "reason": "active_outbox_gate",
                "approval_gate": gate,
            })
            continue

        lease_until = _dt(task.get("lease_until"))
        if (
            str(task.get("processing_state") or "") == "claimed"
            and lease_until
            and lease_until > now_dt
        ):
            skipped.append({"task_id": task_id, "reason": "active_lease"})
            continue

        if _fulfilled_task_guard(task) != candidate.get("task_guard"):
            skipped.append({"task_id": task_id, "reason": "task_changed"})
            continue

        current_match = _fulfilled_task_match(conn, task)
        if (
            not current_match
            or current_match["inferred_task_type"] != candidate["inferred_task_type"]
            or current_match["reason"] != candidate["reason"]
            or current_match["evidence"] != candidate["evidence"]
        ):
            skipped.append({
                "task_id": task_id,
                "reason": "fulfilled_evidence_changed",
                "detected_reason": candidate["reason"],
                "current_reason": current_match["reason"] if current_match else None,
            })
            continue

        # Reply-satisfied waiting/no-reply tasks already have a richer Safe Write
        # transition that closes the stale wait, creates/updates reply_review, and
        # resolves reply-running notifications. Do not preempt that V2 behavior
        # with a generic terminal close here.
        if candidate["reason"] == "waiting_condition_satisfied_by_reply":
            skipped.append({
                "task_id": task_id,
                "reason": "owned_by_reply_transition",
                "reply_event_id": candidate["evidence"].get("reply_event_id"),
            })
            continue

        guard = candidate["task_guard"]
        cur = conn.execute(
            """UPDATE tasks
               SET status='done',done_at=?,processing_state='done',
                   claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                   last_run_id=?,last_worker_at=?,updated_at=?
               WHERE id=? AND status='open'
                 AND customer_id IS ? AND action IS ? AND note IS ? AND kind IS ?
                 AND due_date IS ? AND is_send IS ? AND processing_state IS ?
                 AND event_id IS ? AND sent_event_id IS ? AND updated_at IS ?""",
            (
                now, run_id, now, now, task_id,
                guard["customer_id"], guard["action"], guard["note"], guard["kind"],
                guard["due_date"], guard["is_send"], guard["processing_state"],
                guard["event_id"], guard["sent_event_id"], guard["updated_at"],
            ),
        )
        if cur.rowcount != 1:
            skipped.append({"task_id": task_id, "reason": "concurrent_change"})
            continue

        SV.log_change(
            conn, "tasks", task_id, "status", "open", "done",
            reason=_fulfilled_close_reason(candidate),
            actor="task_worker",
        )
        closed.append({
            "task_id": task_id,
            "reason": candidate["reason"],
            "evidence": candidate["evidence"],
        })

    return {
        "detected_count": snap["fulfilled_count"],
        "closed_count": len(closed),
        "skipped_count": len(skipped),
        "closed": closed,
        "skipped": skipped,
    }


def _reliable_sent_event(event: dict | None) -> bool:
    if not event:
        return False
    if str(event.get("direction") or "").lower() not in {"out", "outbound"}:
        return False
    # Strong transport evidence remains authoritative even when a legacy event's
    # channel was misclassified during import.
    if event.get("message_id"):
        return True
    source = str(event.get("source") or "").lower()
    if "email mcp" in source or ("whatsapp" in source and "自动回写" in source):
        return True

    # Free-text legacy evidence is accepted only on a real communication channel.
    # Administrative/preparation events such as channel='other' can contain text
    # like “历史记录确认已发送” or “取消重复开发”; that prose is not transport proof
    # and must never unlock an automatic no-reply follow-up.
    channel = str(event.get("channel") or "").strip().lower()
    if channel not in {"email", "whatsapp"}:
        return False

    text = " ".join(
        str(event.get(k) or "") for k in ("event_type", "summary", "body", "outcome")
    ).lower()
    ambiguous = any(x in text for x in (
        "已发送或定时", "定时发送已设置", "待邮件系统执行", "待执行", "准备发送",
    ))
    explicit = any(x in text for x in (
        "发送成功", "已发送", "邮件已发送", "补发邮件已发送", "whatsapp已发送",
    ))
    return bool(explicit and not ambiguous)


def load_task_context(conn, task_id: str) -> dict:
    """Load the complete deterministic fact context required before any copy generation."""
    task = _one(
        conn,
        """SELECT t.*,c.name AS customer_name,c.status AS customer_status,
                  c.excluded AS customer_excluded,c.exclude_reason,
                  c.first_touch_at,c.last_touch_at,c.updated_at AS customer_updated_at
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.id=?""",
        (task_id,),
    )
    if not task:
        raise KeyError(f"task not found: {task_id}")
    cid = task["customer_id"]
    task_opportunity_id = str(task.get("opportunity_id") or "").strip() or None

    contacts = _many(
        conn,
        """SELECT * FROM contacts WHERE customer_id=?
           ORDER BY is_primary DESC,is_fallback DESC,id""",
        (cid,),
    )
    timeline = _many(
        conn,
        """SELECT * FROM events WHERE customer_id=?
           ORDER BY COALESCE(occurred_at_bj,created_at) DESC,id DESC LIMIT 50""",
        (cid,),
    )
    latest_outbound_event = _one(
        conn,
        """SELECT * FROM events WHERE customer_id=? AND direction IN ('out','outbound')
           ORDER BY COALESCE(occurred_at_bj,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    latest_reply_event = _one(
        conn,
        """SELECT * FROM events
           WHERE customer_id=? AND direction IN ('in','inbound')
             AND (event_type='客户回复' OR (channel='web_form' AND event_type='询价'))
             AND IFNULL(occurred_at_bj,'')<>''
           ORDER BY occurred_at_bj DESC,id DESC LIMIT 1""",
        (cid,),
    )
    refs = _source_refs(task)
    source_task = None
    if refs["source_task_id"]:
        source_task = _one(
            conn, "SELECT * FROM tasks WHERE id=? AND customer_id=?",
            (refs["source_task_id"], cid),
        )
    anchor_event_ids = []
    for value in (
        task.get("sent_event_id"),
        task.get("event_id"),
        refs["source_event_id"],
        (source_task or {}).get("sent_event_id"),
        (source_task or {}).get("event_id"),
    ):
        value = str(value or "").strip()
        if value and value not in anchor_event_ids:
            anchor_event_ids.append(value)
    anchor_events = []
    for event_id in anchor_event_ids:
        event = _one(
            conn,
            "SELECT * FROM events WHERE id=? AND customer_id=?",
            (event_id, cid),
        )
        if event:
            anchor_events.append(event)
    reliable_anchor_events = [x for x in anchor_events if _reliable_sent_event(x)]

    anchor_email_outbox = None
    anchor_task_ids = [task["id"]]
    if refs["source_task_id"]:
        anchor_task_ids.append(refs["source_task_id"])
    for anchor_task_id in anchor_task_ids:
        anchor_email_outbox = _one(
            conn,
            """SELECT * FROM email_outbox
               WHERE customer_id=? AND task_id=?
                 AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
               ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
            (cid, anchor_task_id),
        )
        if anchor_email_outbox:
            break
    if not anchor_email_outbox and anchor_event_ids:
        placeholders = ",".join("?" for _ in anchor_event_ids)
        anchor_email_outbox = _one(
            conn,
            f"""SELECT * FROM email_outbox
                WHERE customer_id=? AND crm_event_id IN ({placeholders})
                  AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
                ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
            (cid, *anchor_event_ids),
        )
    latest_sent_email = _one(
        conn,
        """SELECT * FROM email_outbox
           WHERE customer_id=? AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))
           ORDER BY COALESCE(sent_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    latest_inbound_email = _one(
        conn,
        """SELECT * FROM email_inbound
           WHERE customer_id=? AND kind='reply' AND match_status='applied'
           ORDER BY COALESCE(received_at_bj,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    latest_sent_whatsapp = _one(
        conn,
        """SELECT * FROM whatsapp_outbox
           WHERE customer_id=?
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)
           ORDER BY COALESCE(executed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    latest_inbound_whatsapp = _one(
        conn,
        """SELECT * FROM whatsapp_inbound
           WHERE customer_id=? AND direction='inbound' AND match_status='applied'
           ORDER BY COALESCE(timestamp_text,created_at,updated_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    latest_bounce = _one(
        conn,
        """SELECT * FROM email_bounces
           WHERE customer_id=? AND match_status IN ('applied','contact_only')
           ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    historical_bounced_emails = [
        str(r["bounce_addr"] or "").strip().lower()
        for r in conn.execute(
            """SELECT DISTINCT bounce_addr FROM events
               WHERE customer_id=? AND TRIM(IFNULL(bounce_addr,''))<>''""",
            (cid,),
        ).fetchall()
        if str(r["bounce_addr"] or "").strip()
    ]
    task_bounce = None
    if task.get("event_id"):
        task_bounce = _one(
            conn,
            """SELECT * FROM email_bounces
               WHERE event_id=? AND customer_id=?
                 AND match_status IN ('applied','contact_only')
               ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
            (task.get("event_id"), cid),
        )
    if task_opportunity_id:
        active_email_outbox = _many(
            conn,
            """SELECT e.* FROM email_outbox e
               WHERE e.customer_id=?
                 AND e.status NOT IN ('sent','sent_archive_failed','cancelled','failed')
                 AND (e.task_id IS NULL OR e.task_id IN (
                   SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=?
                 ))
               ORDER BY COALESCE(e.updated_at,e.created_at) DESC,e.id DESC""",
            (cid, task_opportunity_id),
        )
        active_whatsapp_outbox = _many(
            conn,
            """SELECT w.* FROM whatsapp_outbox w
               WHERE w.customer_id=? AND w.status NOT IN ('sent','cancelled','failed')
                 AND COALESCE(w.extension_status,'')<>'sent'
                 AND (w.task_id IS NULL OR w.task_id IN (
                   SELECT id FROM tasks WHERE opportunity_id IS NULL OR opportunity_id=?
                 ))
               ORDER BY COALESCE(w.updated_at,w.created_at) DESC,w.id DESC""",
            (cid, task_opportunity_id),
        )
        open_tasks = _many(
            conn,
            """SELECT * FROM tasks WHERE customer_id=? AND status='open'
                 AND (opportunity_id IS NULL OR opportunity_id=?)
               ORDER BY COALESCE(due_date,'9999-12-31'),id""",
            (cid, task_opportunity_id),
        )
    else:
        active_email_outbox = _many(
            conn,
            """SELECT * FROM email_outbox
               WHERE customer_id=? AND status NOT IN ('sent','sent_archive_failed','cancelled','failed')
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
            (cid,),
        )
        active_whatsapp_outbox = _many(
            conn,
            """SELECT * FROM whatsapp_outbox
               WHERE customer_id=? AND status NOT IN ('sent','cancelled','failed')
                 AND COALESCE(extension_status,'')<>'sent'
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
            (cid,),
        )
        open_tasks = _many(
            conn,
            """SELECT * FROM tasks WHERE customer_id=? AND status='open'
               ORDER BY COALESCE(due_date,'9999-12-31'),id""",
            (cid,),
        )
    latest_email_ai = _one(
        conn,
        """SELECT * FROM email_reply_analysis WHERE customer_id=?
           ORDER BY COALESCE(analyzed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    latest_whatsapp_ai = _one(
        conn,
        """SELECT * FROM whatsapp_reply_assist WHERE customer_id=?
           ORDER BY COALESCE(analyzed_at,updated_at,created_at) DESC,id DESC LIMIT 1""",
        (cid,),
    )
    email_attempts = conn.execute(
        """SELECT COUNT(*) FROM email_outbox
           WHERE customer_id=? AND (sent_at IS NOT NULL OR status IN ('sent','sent_archive_failed'))""",
        (cid,),
    ).fetchone()[0]
    whatsapp_attempts = conn.execute(
        """SELECT COUNT(*) FROM whatsapp_outbox
           WHERE customer_id=?
             AND (status='sent' OR extension_status='sent' OR executed_at IS NOT NULL)""",
        (cid,),
    ).fetchone()[0]
    task_created_raw = str(task.get("created_at") or "").strip()

    if task_opportunity_id:
        task_opportunity = _one(
            conn,
            "SELECT * FROM sales_opportunities WHERE id=? AND customer_id=?",
            (task_opportunity_id, cid),
        )
        active_opportunities = (
            [task_opportunity]
            if task_opportunity and task_opportunity.get("stage") not in {"won", "lost"}
            else []
        )
        source_candidate_id = str((task_opportunity or {}).get("source_candidate_id") or "").strip()
        linked_prospect_candidates = (
            _many(
                conn,
                """SELECT * FROM prospect_candidates
                   WHERE id=? AND crm_customer_id=?
                   ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
                (source_candidate_id, cid),
            )
            if source_candidate_id else []
        )
    else:
        task_opportunity = None
        active_opportunities = _many(
            conn,
            """SELECT * FROM sales_opportunities
               WHERE customer_id=? AND stage NOT IN ('won','lost')
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
            (cid,),
        )
        linked_prospect_candidates = _many(
            conn,
            """SELECT * FROM prospect_candidates
               WHERE crm_customer_id=?
               ORDER BY COALESCE(updated_at,created_at) DESC,id DESC""",
            (cid,),
        )
    source_candidate_ids = {
        str(x.get("id")) for x in linked_prospect_candidates if x.get("id")
    }
    source_candidate_ids.update(
        str(x.get("source_candidate_id"))
        for x in active_opportunities
        if x.get("source_candidate_id")
    )
    recent_source_evidence = []
    if source_candidate_ids and task_created_raw:
        placeholders = ",".join("?" for _ in source_candidate_ids)
        recent_source_evidence = _many(
            conn,
            f"""SELECT * FROM prospect_evidence
                WHERE candidate_id IN ({placeholders})
                  AND IFNULL(created_at,'')>=?
                ORDER BY created_at DESC,id DESC""",
            (*sorted(source_candidate_ids), task_created_raw),
        )
    recent_user_changes = []
    user_change_baseline = task_created_raw
    if task_created_raw:
        baseline_row = _one(
            conn,
            """SELECT MAX(changed_at) AS changed_at
               FROM change_log
               WHERE entity='tasks' AND entity_id=?
                 AND lower(IFNULL(actor,'')) IN ('web','user','human')
                 AND (
                   field IN (
                     'action','note','due_date','priority','kind','is_send',
                     'task_type','auto_policy','policy_json','requires_approval',
                     'max_attempts'
                   )
                   OR (
                     field='status'
                     AND lower(trim(IFNULL(new_value,'')))='open'
                   )
                 )""",
            (task["id"],),
        )
        candidate_baseline = str((baseline_row or {}).get("changed_at") or "").strip()
        if candidate_baseline and candidate_baseline > user_change_baseline:
            user_change_baseline = candidate_baseline
        human_rows = _many(
            conn,
            """SELECT * FROM change_log
               WHERE IFNULL(changed_at,'')>?
                 AND lower(IFNULL(actor,'')) IN ('web','user','human')
               ORDER BY changed_at DESC,id DESC LIMIT 200""",
            (user_change_baseline,),
        )
        contact_ids = {str(x.get("id")) for x in contacts if x.get("id")}
        opportunity_ids = {
            str(x.get("id")) for x in active_opportunities if x.get("id")
        }
        for change in human_rows:
            entity = str(change.get("entity") or "")
            entity_id = str(change.get("entity_id") or "")
            field = str(change.get("field") or "")
            if (
                entity == "tasks"
                and entity_id == task["id"]
                and field in {
                    "status", "done_at", "processing_state", "claimed_by",
                    "claimed_at", "lease_until", "last_run_id",
                    "last_worker_at", "updated_at",
                }
            ):
                # Completing/reopening a Task is workflow control, not new
                # customer/business evidence. It must not permanently block
                # a later read-only internal review.
                continue
            if (
                (entity == "customers" and entity_id == cid)
                or (entity == "tasks" and entity_id == task["id"])
                or (entity == "contacts" and entity_id in contact_ids)
                or (
                    entity == "sales_opportunities"
                    and entity_id in opportunity_ids
                )
            ):
                recent_user_changes.append(change)

    commercial_assessment = None
    if (
        task_opportunity_id
        and str(task.get("task_type") or "") == "opportunity_prepare_quote_sample"
    ):
        # P1-04 fact loading must remain read-only and local. Queue/Shadow/Safe-Write
        # never hits the shared quote-history network endpoint; price lookup belongs
        # to the later explicit commercial Draft step.
        commercial_assessment = OCS.assess(
            conn, task_opportunity_id, fetch_quote_history=False
        )

    return {
        "task": task,
        "customer": {
            "id": cid,
            "name": task.get("customer_name"),
            "status": task.get("customer_status"),
            "excluded": bool(task.get("customer_excluded")),
            "exclude_reason": task.get("exclude_reason"),
            "first_touch_at": task.get("first_touch_at"),
            "last_touch_at": task.get("last_touch_at"),
        },
        "contacts": contacts,
        "timeline": timeline,
        "latest_outbound_event": latest_outbound_event,
        "latest_reply_event": latest_reply_event,
        "source_refs": refs,
        "source_task": source_task,
        "anchor_events": anchor_events,
        "reliable_anchor_events": reliable_anchor_events,
        "anchor_email_outbox": anchor_email_outbox,
        "latest_sent_email": latest_sent_email,
        "latest_inbound_email": latest_inbound_email,
        "latest_sent_whatsapp": latest_sent_whatsapp,
        "latest_inbound_whatsapp": latest_inbound_whatsapp,
        "latest_bounce": latest_bounce,
        "historical_bounced_emails": historical_bounced_emails,
        "task_bounce": task_bounce,
        "active_email_outbox": active_email_outbox,
        "active_whatsapp_outbox": active_whatsapp_outbox,
        "open_tasks": open_tasks,
        "latest_email_ai": latest_email_ai,
        "latest_whatsapp_ai": latest_whatsapp_ai,
        "active_opportunities": active_opportunities,
        "task_opportunity": task_opportunity,
        "task_opportunity_id": task_opportunity_id,
        "commercial_assessment": commercial_assessment,
        "linked_prospect_candidates": linked_prospect_candidates,
        "recent_source_evidence": recent_source_evidence,
        "recent_user_changes": recent_user_changes,
        "user_change_baseline": user_change_baseline or None,
        "attempts": {
            "email_sent": int(email_attempts),
            "whatsapp_sent": int(whatsapp_attempts),
            "total_sent": int(email_attempts) + int(whatsapp_attempts),
        },
    }


def evaluate_task_facts(context: dict, classification: dict | None = None) -> dict:
    """Evaluate facts in the P1-mandated order before deciding whether a draft is allowed."""
    task = context["task"]
    classification = classification or classify_task(task)
    task_type = classification["inferred_task_type"]
    task_created = _dt(task.get("created_at"))

    anchor_email_sent_at = _time_of(
        context.get("anchor_email_outbox"), "sent_at", "updated_at", "created_at"
    )
    anchor_event_sent_at = None
    for event in context.get("reliable_anchor_events") or []:
        anchor_event_sent_at = _max_time(
            anchor_event_sent_at, _time_of(event, "occurred_at_bj", "created_at")
        )
    direct_wa_sent = (
        context.get("latest_sent_whatsapp")
        if (context.get("latest_sent_whatsapp") or {}).get("task_id") == task.get("id")
        else None
    )
    direct_wa_sent_at = _time_of(
        direct_wa_sent, "executed_at", "updated_at", "created_at"
    )
    last_sent_at = _max_time(
        anchor_email_sent_at, anchor_event_sent_at, direct_wa_sent_at
    )
    if anchor_email_sent_at:
        sent_evidence_source = "linked_email_outbox"
    elif anchor_event_sent_at:
        sent_evidence_source = "linked_timeline_event"
    elif direct_wa_sent_at:
        sent_evidence_source = "linked_whatsapp_outbox"
    else:
        sent_evidence_source = None

    # A waiting/no-reply Task naturally refers to the customer's latest reliable
    # outbound that happened before the Task was created, even when older legacy
    # data did not persist source_task_id/sent_event_id links.  Email MCP / WA
    # Scheduler reconciliation runs before General Task Worker in the orchestrator,
    # so these rows are transport-confirmed evidence, not planned-send intent.
    inferred_email_anchor = None
    inferred_wa_anchor = None
    inferred_event_anchor = None
    if task_type in {"waiting_reply", "no_reply_followup"} and last_sent_at is None:
        latest_email = context.get("latest_sent_email") or {}
        latest_wa = context.get("latest_sent_whatsapp") or {}
        latest_event = context.get("latest_outbound_event") or {}
        latest_email_at = _time_of(latest_email, "sent_at", "updated_at", "created_at")
        latest_wa_at = _time_of(latest_wa, "executed_at", "updated_at", "created_at")
        latest_event_at = (
            _time_of(latest_event, "occurred_at_bj", "created_at")
            if _reliable_sent_event(latest_event) else None
        )
        candidates = []
        if latest_email_at and (task_created is None or latest_email_at <= task_created):
            candidates.append((latest_email_at, "email", latest_email))
        if latest_wa_at and (task_created is None or latest_wa_at <= task_created):
            candidates.append((latest_wa_at, "whatsapp", latest_wa))
        if latest_event_at and (task_created is None or latest_event_at <= task_created):
            candidates.append((latest_event_at, "event", latest_event))
        if candidates:
            inferred_at, inferred_kind, inferred_row = max(candidates, key=lambda x: x[0])
            last_sent_at = inferred_at
            if inferred_kind == "email":
                inferred_email_anchor = inferred_row
                sent_evidence_source = "latest_confirmed_email_before_wait_task"
            elif inferred_kind == "whatsapp":
                inferred_wa_anchor = inferred_row
                sent_evidence_source = "latest_confirmed_whatsapp_before_wait_task"
            else:
                inferred_event_anchor = inferred_row
                sent_evidence_source = "latest_confirmed_outbound_event_before_wait_task"

    # 旧 first_touch 若之后客户已有任一可靠实发，则原首触达已被取代。
    # 此 fallback 仅限 first_touch；waiting/no_reply 仍必须有具体发送锚点。
    if task_type == "first_touch" and last_sent_at is None:
        latest_email_at = _time_of(
            context.get("latest_sent_email"), "sent_at", "updated_at", "created_at"
        )
        latest_wa_at = _time_of(
            context.get("latest_sent_whatsapp"), "executed_at", "updated_at", "created_at"
        )
        latest_event = context.get("latest_outbound_event")
        latest_event_at = (
            _time_of(latest_event, "occurred_at_bj", "created_at")
            if _reliable_sent_event(latest_event)
            else None
        )
        superseding = _max_time(latest_email_at, latest_wa_at, latest_event_at)
        if superseding and (task_created is None or superseding >= task_created):
            last_sent_at = superseding
            sent_evidence_source = "customer_outbound_after_first_touch_task"

    email_reply_at = _time_of(
        context.get("latest_inbound_email"), "received_at_bj", "updated_at", "created_at"
    )
    # timestamp_text is not guaranteed normalized, so created_at/updated_at remain
    # the reliable fallback for branch decisions.
    wa_reply_at = _time_of(
        context.get("latest_inbound_whatsapp"), "created_at", "updated_at", "timestamp_text"
    )
    last_reply_at = _max_time(email_reply_at, wa_reply_at)

    linked_email_reply = bool(
        context.get("latest_inbound_email")
        and (
            context["latest_inbound_email"].get("task_id") == task.get("id")
            or (
                task.get("event_id")
                and context["latest_inbound_email"].get("event_id") == task.get("event_id")
            )
        )
    )
    reply_exists = bool(
        last_reply_at
        and (
            task_type == "reply_review"
            or linked_email_reply
            or last_sent_at is None
            or last_reply_at >= last_sent_at
        )
    )
    if task_type == "referral_followup":
        # The referral source event is the reason this fresh-contact Task exists;
        # it must not immediately satisfy the Task's own "reply" branch. Only a
        # later inbound received after Task creation supersedes referral drafting.
        reply_exists = bool(
            last_reply_at and task_created and last_reply_at > task_created
        )
    if str(task.get("task_type") or "") in {
        "opportunity_prepare_quote_sample",
        "opportunity_clarify_need",
        "opportunity_follow_quote_sample",
        "opportunity_trial_feedback",
        "opportunity_resolve_terms",
        "opportunity_contact_followup",
    }:
        # Opportunity customer-facing Tasks are created from already-consumed
        # commercial context. A historical reply must not invalidate the fresh
        # Task; only a later inbound after this Task was created can supersede it.
        reply_exists = bool(
            last_reply_at and task_created and last_reply_at > task_created
        )

    effective_email_anchor = context.get("anchor_email_outbox") or inferred_email_anchor
    bounce_at = _time_of(
        context.get("latest_bounce"), "bounced_at", "updated_at", "created_at"
    )
    bounce_linked = bool(
        context.get("latest_bounce")
        and effective_email_anchor
        and context["latest_bounce"].get("outbox_id") == effective_email_anchor.get("id")
    )
    bounce_recipient = str((context.get("latest_bounce") or {}).get("recipient") or "").strip().lower()
    anchor_to = {
        addr.strip().lower()
        for _, addr in getaddresses([
            str((effective_email_anchor or {}).get("to_addr") or "")
        ])
        if addr and addr.strip()
    }
    bounce_hits_primary = bool(
        bounce_linked
        and (
            bounce_recipient in anchor_to
            or str((effective_email_anchor or {}).get("delivery_status") or "") == "bounced"
        )
    )
    bounce_exists = bool(
        bounce_at and (
            bounce_hits_primary
            or (
                anchor_email_sent_at is None
                and anchor_event_sent_at is not None
                and bounce_at >= anchor_event_sent_at
            )
        )
    )
    sent_exists = bool(last_sent_at)

    unresolved_research_contact_exists = any(
        str(c.get("source") or "").startswith("Agent官网研究:")
        and str(c.get("verify_result") or "") == "待核验"
        and bool(c.get("is_do_not_send"))
        for c in context.get("contacts") or []
    )
    new_contact_exists = unresolved_research_contact_exists or any(
        _dt(c.get("verified_at"))
        and (task_created is None or _dt(c.get("verified_at")) >= task_created)
        for c in context.get("contacts") or []
    )
    new_opportunity_exists = any(
        _dt(o.get("updated_at") or o.get("created_at"))
        and (
            task_created is None
            or _dt(o.get("updated_at") or o.get("created_at")) >= task_created
        )
        for o in context.get("active_opportunities") or []
    )
    new_source_evidence_exists = bool(context.get("recent_source_evidence"))
    new_user_input_exists = bool(context.get("recent_user_changes"))
    new_timeline_event_exists = _new_timeline_event_since_task(context)
    active_outboxes = (
        (context.get("active_email_outbox") or [])
        + (context.get("active_whatsapp_outbox") or [])
    )
    new_draft_exists = any(
        row.get("task_id") == task.get("id")
        or (
            _dt(row.get("created_at"))
            and (task_created is None or _dt(row.get("created_at")) >= task_created)
        )
        for row in active_outboxes
    )
    awaiting_approval = any(
        str(row.get("approval_status") or "") == "awaiting_approval"
        for row in active_outboxes
    )

    # Structured Tasks use their explicit attempt cap. Legacy Tasks keep the P1
    # behavior: expose real sends but do not invent a cap from prose.
    attempt_count = int((context.get("attempts") or {}).get("total_sent") or 0)
    attempt_index = int(task.get("attempt_index") or 0)
    max_attempts = None
    max_attempts_reached = None
    if str(task.get("task_type") or "").strip() and task.get("max_attempts") is not None:
        try:
            max_attempts = int(task.get("max_attempts"))
        except (TypeError, ValueError):
            max_attempts = None
        if max_attempts is not None and max_attempts > 0:
            if task_type == "referral_followup":
                # Referral attempts are per newly referred contact; older sends to
                # other contacts at the same company must not consume this budget.
                max_attempts_reached = attempt_index >= max_attempts
            else:
                max_attempts_reached = max(attempt_count, attempt_index) >= max_attempts

    customer = context.get("customer") or {}
    customer_status = str(customer.get("status") or "").lower()
    customer_paused = any(
        x in customer_status for x in ("暂停", "停止联系", "do_not_contact", "stopped")
    )
    contacts = context.get("contacts") or []
    all_contacts_blocked = bool(contacts) and all(bool(c.get("is_do_not_send")) for c in contacts)
    should_pause = bool(customer.get("excluded") or customer_paused or all_contacts_blocked)

    requires_previous_send = task_type in {"waiting_reply", "no_reply_followup"}
    sent_state_missing = bool(requires_previous_send and not sent_exists)

    if reply_exists:
        primary_branch = "reply"
    elif bounce_exists:
        primary_branch = "bounce"
    elif task_type == "first_touch" and sent_exists:
        primary_branch = "already_sent"
    elif sent_state_missing:
        primary_branch = "sent_state_missing"
    elif awaiting_approval:
        primary_branch = "awaiting_approval"
    elif new_draft_exists:
        primary_branch = "existing_draft"
    elif max_attempts_reached:
        primary_branch = "max_attempts"
    elif should_pause:
        primary_branch = "pause"
    elif task_type in {"waiting_reply", "no_reply_followup"}:
        primary_branch = "no_reply"
    else:
        primary_branch = "ready_for_handler"

    may_prepare_draft = (
        not reply_exists
        and not bounce_exists
        and not (task_type == "first_touch" and sent_exists)
        and not sent_state_missing
        and not new_draft_exists
        and not awaiting_approval
        and not should_pause
        and max_attempts_reached is not True
    )
    ordered = [
        {"name": "reply_exists", "value": reply_exists},
        {"name": "bounce_exists", "value": bounce_exists},
        {"name": "sent_exists", "value": sent_exists},
        {"name": "new_contact_exists", "value": new_contact_exists},
        {"name": "new_source_evidence_exists", "value": new_source_evidence_exists},
        {"name": "new_opportunity_exists", "value": new_opportunity_exists},
        {"name": "new_user_input_exists", "value": new_user_input_exists},
        {"name": "new_timeline_event_exists", "value": new_timeline_event_exists},
        {"name": "new_draft_exists", "value": new_draft_exists},
        {"name": "awaiting_approval", "value": awaiting_approval},
        {"name": "max_attempts_reached", "value": max_attempts_reached},
        {"name": "should_pause", "value": should_pause},
        {"name": "may_prepare_draft", "value": may_prepare_draft},
    ]
    return {
        "decision_order": ordered,
        "primary_branch": primary_branch,
        "reply_exists": reply_exists,
        "bounce_exists": bounce_exists,
        "sent_exists": sent_exists,
        "sent_evidence_source": sent_evidence_source,
        "inferred_prior_email_id": (inferred_email_anchor or {}).get("id"),
        "inferred_prior_whatsapp_id": (inferred_wa_anchor or {}).get("id"),
        "inferred_prior_event_id": (inferred_event_anchor or {}).get("id"),
        "last_sent_at": last_sent_at.strftime("%Y-%m-%d %H:%M:%S") if last_sent_at else None,
        "last_reply_at": last_reply_at.strftime("%Y-%m-%d %H:%M:%S") if last_reply_at else None,
        "new_contact_exists": new_contact_exists,
        "unresolved_research_contact_exists": unresolved_research_contact_exists,
        "new_source_evidence_exists": new_source_evidence_exists,
        "new_opportunity_exists": new_opportunity_exists,
        "new_user_input_exists": new_user_input_exists,
        "new_timeline_event_exists": new_timeline_event_exists,
        "new_draft_exists": new_draft_exists,
        "awaiting_approval": awaiting_approval,
        "attempt_count": attempt_count,
        "max_attempts": max_attempts,
        "max_attempts_reached": max_attempts_reached,
        "should_pause": should_pause,
        "all_contacts_blocked": all_contacts_blocked,
        "sent_state_missing": sent_state_missing,
        "may_prepare_draft": may_prepare_draft,
    }


def _context_refs(context: dict) -> dict:
    return {
        "task_id": context["task"]["id"],
        "customer_id": context["task"]["customer_id"],
        "contact_ids": [x["id"] for x in context.get("contacts") or []],
        "latest_sent_email_id": (context.get("latest_sent_email") or {}).get("id"),
        "latest_reply_event_id": (context.get("latest_reply_event") or {}).get("id"),
        "anchor_email_outbox_id": (context.get("anchor_email_outbox") or {}).get("id"),
        "anchor_event_ids": [x["id"] for x in context.get("anchor_events") or []],
        "source_task_id": (context.get("source_refs") or {}).get("source_task_id"),
        "source_event_id": (context.get("source_refs") or {}).get("source_event_id"),
        "latest_inbound_email_id": (context.get("latest_inbound_email") or {}).get("id"),
        "latest_sent_whatsapp_id": (context.get("latest_sent_whatsapp") or {}).get("id"),
        "latest_inbound_whatsapp_id": (context.get("latest_inbound_whatsapp") or {}).get("id"),
        "latest_bounce_id": (context.get("latest_bounce") or {}).get("id"),
        "open_task_ids": [x["id"] for x in context.get("open_tasks") or []],
        "latest_email_ai_id": (context.get("latest_email_ai") or {}).get("id"),
        "latest_whatsapp_ai_id": (context.get("latest_whatsapp_ai") or {}).get("id"),
    }


def plan_task_action(context: dict, classification: dict, facts: dict) -> dict:
    """Translate deterministic facts into a Shadow/Safe-Write action plan.

    This function never writes data and never calls a Provider. Draft-producing
    actions remain hypothetical until Draft Mode is explicitly implemented.
    """
    task = context["task"]
    task_type = classification["inferred_task_type"]
    action = str(task.get("action") or "")
    note = str(task.get("note") or "")
    text = f"{action} {note}"
    branch = facts["primary_branch"]
    structured_policy = _structured_policy(task)
    is_structured = structured_policy is not None

    def out(action_name: str, reason: str, *, terminal: bool = False,
            requires_provider: bool = False, requires_human: bool = False) -> dict:
        return {
            "action": action_name,
            "reason": reason,
            "terminal_for_task": terminal,
            "requires_provider": requires_provider,
            "requires_human": requires_human,
            "creates_external_send": False,
            "approves_external_send": False,
            "schedules_external_send": False,
        }

    # Evidence-review actions belong to a human. A historical reply is not
    # permission to close/recreate them via the generic no-reply handler.
    if (
        task_type == "opportunity_stage"
        and str(task.get("task_type") or "") == "opportunity_explicit_action"
    ):
        return out(
            "would_require_human_decision",
            "报价/样品事实或自定义商业动作需要人工核实；不能用历史回复自动关闭",
            requires_human=True,
        )

    # Opportunity internal tasks are owned by the dedicated executor.
    # A prior customer reply is context, NOT proof that company research,
    # qualification or opportunity waiting/review has completed.
    # In the Tecnoprodukt loop the generic reply branch kept closing
    # newly materialized research tasks at every orchestrator cycle.
    if (
        task_type == "opportunity_stage"
        and str(task.get("task_type") or "") in {
            "opportunity_research_company", "opportunity_qualify",
            "opportunity_nurture_review", "opportunity_research_dependency",
        }
    ):
        return out(
            "would_execute_opportunity_stage_workflow",
            "Opportunity 专用执行器判断完成条件，不得用历史客户回复关闭内部商机任务",
        )

    # Generic fact branches apply after opportunity executor routing.
    if branch == "reply" and task_type == "reply_review":
        return out(
            "would_route_reply_workflow",
            "当前 Task 本身就是回复处理事项，保留给回复分析/草稿流程，不自动关闭",
        )
    if branch == "reply":
        return out(
            "would_close_wait_and_route_reply",
            "已存在真实客户回复；原 waiting/no-reply 条件不再成立",
            terminal=True,
        )
    if task_type == "bounce_recovery":
        bounce = context.get("task_bounce") or context.get("latest_bounce")
        structured_policy = _structured_policy(task) or {}
        if (
            str(task.get("auto_policy") or "") == "prepare_whatsapp"
            and str(structured_policy.get("channel") or "") == "whatsapp"
            and bool(task.get("is_send"))
        ):
            return out(
                "would_prepare_bounce_recovery_whatsapp_draft",
                "退信恢复已切换到 accepted WhatsApp；等待后续专用草稿步骤，仍需人工审批",
                requires_provider=True,
            )
        fallback = None
        fallback_error = "missing_bounce_record"
        if bounce:
            selection = EBS.select_accepted_email_from_contacts(
                context.get("contacts") or [],
                bounced_email=str(bounce.get("recipient") or ""),
                preferred_contact_id=str(bounce.get("fallback_contact_id") or "") or None,
                historical_bounced_emails=context.get("historical_bounced_emails") or [],
            )
            fallback = selection.get("contact")
            fallback_error = selection.get("status") or "no_accepted_email"
        if fallback:
            if not task.get("is_send"):
                return out(
                    "would_activate_bounce_fallback",
                    f"退信恢复已选出优先已核验可发替代邮箱：{fallback.get('email')}；先切换 recovery Task 到可生成草稿状态",
                )
            return out(
                "would_prepare_bounce_recovery_draft",
                f"退信恢复已有优先已核验可发替代邮箱：{fallback.get('email')}",
                requires_provider=True,
            )
        return out(
            "would_research_bounce_recovery",
            f"退信恢复尚无同客户 accepted email：{fallback_error}",
        )

    if branch == "bounce":
        return out(
            "would_route_bounce_recovery",
            "已存在与发送锚点关联的退信证据",
        )
    if branch == "sent_state_missing":
        return out(
            "would_block_sent_state_uncertain",
            "找不到与本 Task 对应的可靠真实发送证据，禁止按无回复继续",
            requires_human=True,
        )
    if branch == "awaiting_approval":
        return out(
            "would_wait_for_approval",
            "已有待审批草稿，禁止创建重复草稿",
        )
    if branch == "existing_draft":
        return out(
            "would_reuse_existing_draft",
            "已有未完成草稿/Outbox，禁止重复生成",
        )
    if branch == "already_sent":
        return out(
            "would_close_superseded_first_touch",
            "旧首触达 Task 已被后续可靠外发取代",
            terminal=True,
        )
    dedicated_opportunity_stage = bool(
        task_type == "opportunity_stage"
        and str(task.get("task_type") or "").strip() in {
            "opportunity_research_company", "opportunity_qualify",
            "opportunity_wait_reply", "opportunity_nurture_review",
            "opportunity_research_dependency",
        }
    )
    if branch == "max_attempts" and not dedicated_opportunity_stage:
        after_max = (
            structured_policy.get("after_max_attempts")
            if is_structured else None
        )
        if after_max == "low_frequency":
            return out(
                "would_roll_low_frequency_review",
                "结构化规则已达到 max_attempts，转低频维护",
                terminal=True,
            )
        if after_max in {"pause_customer", "close_customer_cycle"}:
            return out(
                "would_pause_if_no_change",
                "结构化规则已达到 max_attempts，进入暂停/收口",
                terminal=True,
            )
        return out(
            "would_require_human_decision",
            "已达到结构化 max_attempts，但没有安全的 after_max_attempts 分支",
            requires_human=True,
        )
    if branch == "pause":
        return out(
            "would_close_or_pause",
            "客户/联系人当前处于暂停、排除或 do-not-send 状态",
            terminal=True,
        )

    if _linkedin_action_requested(task) and not LOS.task_note_ready(task):
        return out(
            "would_prepare_linkedin_manual",
            "LinkedIn人工待办资料未完成：先自动补齐主页、背调依据和AI文案，再交给人工执行",
            requires_provider=True,
        )

    if task_type == "reply_review":
        return out("would_route_reply_workflow", "回复处理 Task 进入回复工作流")
    if task_type == "contact_research":
        return out("would_research_contact", "需要补充或核验采购/R&D/业务联系人")
    if task_type == "internal_review":
        if facts.get("new_contact_exists"):
            return out(
                "would_refresh_internal_review_contact",
                "内部复核期间出现新联系人变化；先刷新/核验联系人，不再执行无变化收口",
            )
        if (
            facts.get("new_source_evidence_exists")
            or facts.get("new_opportunity_exists")
        ):
            return out(
                "would_re_score_internal_review_opportunity",
                "内部复核期间出现新来源证据或新商机；先重算 Prospect Score / V3 下一动作",
            )
        if facts.get("new_user_input_exists"):
            return out(
                "would_gate_internal_review_change",
                "内部复核期间存在新的人工修改；禁止自动覆盖用户输入",
                requires_human=True,
            )
        if facts.get("new_timeline_event_exists"):
            return out(
                "would_gate_internal_review_change",
                "内部复核期间出现新的 Timeline 事实；需要重新判断后续动作",
                requires_human=True,
            )
        if is_structured:
            review_action = (
                structured_policy.get("on_no_reply")
                or str(task.get("auto_policy") or "").strip()
            )
            if review_action == "pause_customer":
                return out(
                    "would_pause_if_no_change",
                    "结构化 internal_review 规则要求无回复后暂停",
                    terminal=True,
                )
            if review_action == "low_frequency":
                return out(
                    "would_roll_low_frequency_review",
                    "结构化 internal_review 规则要求转低频维护",
                    terminal=True,
                )
        elif _hit(
            text,
            r"无回复.*(?:暂停|低频|不再主动)", r"仍无回复.*(?:暂停|低频|不再)",
            r"安静收尾", r"无新.*(?:暂停|低频)",
        ):
            return out(
                "would_review_then_pause_or_low_frequency",
                "内部复核规则要求无新变化时进入低频/暂停",
                terminal=True,
            )
        return out("would_internal_review", "执行内部事实复核，不生成客户外发")
    if task_type == "low_frequency_review":
        structured_pause = bool(
            is_structured
            and (
                structured_policy.get("on_no_reply") == "pause_customer"
                or str(task.get("auto_policy") or "") == "pause_customer"
            )
        )
        if structured_pause or (not is_structured and _explicit_pause_requested(task)):
            return out(
                "would_pause_if_no_change",
                "低频复核规则要求无变化时暂停/安静收尾",
                terminal=True,
            )
        return out(
            "would_roll_low_frequency_review",
            "低频维护节点到期；无新变化时仅顺延下一次内部复核",
            terminal=True,
        )
    if task_type == "pause_if_no_change":
        return out(
            "would_pause_if_no_change",
            "规则要求确认无变化后暂停/安静收尾",
            terminal=True,
        )
    if task_type == "reply_prepare_draft":
        return out(
            "would_prepare_reply_routed_draft",
            "P2-06 高置信客户回复已安全路由；仅允许生成 draft/awaiting_approval 草稿，禁止自动批准、排程或发送。",
            requires_provider=True,
        )
    if task_type == "opportunity_stage":
        structured_type = str(task.get("task_type") or "").strip()
        if structured_type in {
            "opportunity_research_company", "opportunity_qualify",
            "opportunity_wait_reply", "opportunity_nurture_review",
            "opportunity_research_dependency",
        }:
            return out(
                "would_execute_opportunity_stage_workflow",
                "V3 Opportunity 内部执行 Task 已到期；仅执行确定性 CRM 状态机，不创建外发",
            )
        if structured_type in {
            "opportunity_clarify_need", "opportunity_follow_quote_sample",
            "opportunity_trial_feedback", "opportunity_resolve_terms",
            "opportunity_contact_followup",
        }:
            if facts.get("may_prepare_draft"):
                return out(
                    "would_prepare_opportunity_followup_draft",
                    "V3 Opportunity 客户沟通 Task 前置事实门禁通过；只允许真实 Provider 生成 awaiting_approval 草稿",
                    requires_provider=True,
                )
            return out(
                "would_block_opportunity_followup_draft",
                "V3 Opportunity 客户沟通安全门禁未通过，不生成替代文案",
                requires_human=True,
            )
        if structured_type == "opportunity_prepare_quote_sample":
            commercial = context.get("commercial_assessment") or {}
            requested = [str(x) for x in commercial.get("requested_work") or []]
            products = [str(x) for x in commercial.get("products") or []]
            documents = [str(x) for x in commercial.get("requested_documents") or []]
            missing = [str(x) for x in commercial.get("missing_required") or []]
            questions = [str(x) for x in commercial.get("non_blocking_questions") or []]
            if commercial.get("status") == "ready":
                detail = (
                    f"客户明确请求={','.join(requested) or '-'}；"
                    f"产品={','.join(products) or '-'}；"
                    f"资料={','.join(documents) or '-'}；"
                    f"可顺带确认={','.join(questions) or '-'}。"
                )
                return out(
                    "would_prepare_commercial_execution",
                    "P1-04 商业事实门禁已通过；" + detail
                    + "本轮只识别执行类型，不查价、不建 Outbox、不发送。",
                )
            return out(
                "would_prepare_commercial_clarification",
                "P1-04 商业事实不足；"
                + f"缺少必须信息={','.join(missing) or commercial.get('reason') or 'unknown'}；"
                + "后续只可生成澄清待审批草稿，本轮不创建外发。",
            )
        if structured_type == "opportunity_explicit_action":
            return out(
                "would_require_human_decision",
                "商机包含用户明确自定义 next_action；保留原意，不由 Worker 自动解释或改写",
                requires_human=True,
            )
        return out(
            "would_require_human_decision",
            f"未知 Opportunity task_type={structured_type}，fail closed",
            requires_human=True,
        )
    if task_type in MANUAL_TYPES:
        return out(
            "would_require_manual_channel",
            "LinkedIn/电话等渠道明确要求人工执行",
            requires_human=True,
        )
    if task_type == "human_only":
        return out(
            "would_require_human_decision",
            "商业/技术判断超出自动维护范围",
            requires_human=True,
        )
    if task_type == "referral_followup":
        if facts.get("may_prepare_draft"):
            return out(
                "would_prepare_referral_draft",
                "高置信客户转介已结构化落库；对新联系人调用真实 Provider 生成首次触达待审批草稿",
                requires_provider=True,
            )
        return out(
            "would_block_referral_draft",
            "转介联系人首次触达安全门禁未通过，不生成替代模板",
            requires_human=True,
        )
    if task_type == "first_touch":
        if facts.get("may_prepare_draft"):
            return out(
                "would_prepare_first_touch_draft",
                "首触达前置事实检查通过；后续只能进入待审批草稿",
                requires_provider=True,
            )
        return out("would_block_first_touch", "首触达安全门禁未通过", requires_human=True)

    if task_type in {"waiting_reply", "no_reply_followup"}:
        if is_structured:
            no_reply_action = (
                structured_policy.get("on_no_reply")
                or (
                    str(task.get("auto_policy") or "").strip()
                    if task_type == "no_reply_followup" else ""
                )
            )
            if no_reply_action == "prepare_followup" and facts.get("may_prepare_draft"):
                if str(structured_policy.get("channel") or "").lower() == "whatsapp":
                    return out(
                        "would_prepare_followup_whatsapp_draft",
                        "结构化 on_no_reply=prepare_followup；沿用最近真实 WhatsApp 渠道生成待审批草稿",
                        requires_provider=True,
                    )
                return out(
                    "would_prepare_followup_draft",
                    "结构化 on_no_reply=prepare_followup，且事实门禁允许准备草稿",
                    requires_provider=True,
                )
            if no_reply_action == "human_review":
                return out(
                    "would_require_human_decision",
                    "结构化无回复分支要求人工复核",
                    requires_human=True,
                )
            if no_reply_action in {"research_contact", "retry_contact"}:
                return out(
                    "would_research_channel_or_contact",
                    "结构化无回复分支要求先研究联系人/备用渠道",
                )
            if no_reply_action == "pause_customer":
                return out(
                    "would_pause_if_no_change",
                    "结构化无回复分支要求暂停客户",
                    terminal=True,
                )
            if no_reply_action == "low_frequency":
                return out(
                    "would_roll_low_frequency_review",
                    "结构化无回复分支要求转低频维护",
                    terminal=True,
                )
            if no_reply_action == "close_customer_cycle":
                return out(
                    "would_pause_or_low_frequency",
                    "结构化无回复分支要求结束本轮客户周期",
                    terminal=True,
                )
            return out(
                "would_continue_waiting_review",
                "结构化 waiting/no-reply 未配置可执行 on_no_reply 动作，保持只读复核",
            )

        # Legacy-only prose routing. Structured Tasks never reach this section.
        followup_now = _hit(
            action,
            r"仅做一次.*(?:确认|跟进)", r"一封更短", r"短转介跟进",
            r"准备一次.*跟进", r"发送跟进", r"简短确认",
            r"经销商产品线型跟进",
            r"评估是否.{0,80}(?:形成|准备).{0,30}跟进",
        )
        if followup_now and facts.get("may_prepare_draft"):
            return out(
                "would_prepare_followup_draft",
                "本节点明确要求一次客户跟进，且事实门禁允许准备草稿",
                requires_provider=True,
            )
        manual_channel = _hit(
            action,
            r"手动.*whatsapp", r"whatsapp.*用户手动", r"未经用户.*不发.*whatsapp",
            r"不自动发.*whatsapp", r"不自动发送.*whatsapp",
        )
        channel_research = _hit(
            action,
            r"核验.*whatsapp", r"官网表单", r"评估官网.*邮箱", r"备用渠道",
        )
        terminal_no_reply = _hit(
            action,
            r"无回复.*(?:暂停|低频|不再主动|不再发送)",
            r"仍无回复.*(?:暂停|低频|不再)",
            r"安静收尾", r"本轮不再主动联系",
        )
        if terminal_no_reply:
            return out(
                "would_pause_or_low_frequency",
                "当前无回复分支明确要求降频、暂停或安静收尾",
                terminal=True,
            )
        if manual_channel:
            return out(
                "would_require_manual_channel",
                "后续渠道明确保留给用户人工处理",
                requires_human=True,
            )
        if channel_research:
            return out(
                "would_research_channel_or_contact",
                "无回复后先核验备用渠道/联系人，不直接生成新外发",
            )
        if _explicit_pause_requested(task):
            return out(
                "would_pause_if_no_change",
                "当前无回复策略明确要求暂停/安静收尾",
                terminal=True,
            )
        if _explicit_low_frequency_requested(task):
            return out(
                "would_roll_low_frequency_review",
                "当前无回复策略明确要求转低频维护，不再创建高频跟进草稿",
                terminal=True,
            )
        if task_type == "no_reply_followup" and facts.get("may_prepare_draft"):
            return out(
                "would_prepare_followup_draft",
                "已确认真实发送且无回复/退信/重复草稿；允许进入 Provider 草稿阶段",
                requires_provider=True,
            )
        return out(
            "would_continue_waiting_review",
            "waiting_reply 未包含可自动执行的新外发规则，保持只读复核",
        )

    return out("would_not_execute", "未匹配安全的自动维护 handler", requires_human=True)


def queue_snapshot(limit: int = 100, *, conn=None, now: datetime.datetime | None = None) -> dict:
    own = conn is None
    conn = conn or get_conn()
    try:
        current = _now(now)
        buckets = {name: [] for name in QUEUE_BUCKETS}
        for task in _load_open_tasks(conn):
            cls = classify_task(task)
            bucket = _queue_bucket(conn, task, cls, current)
            item = {
                "id": task["id"],
                "customer_id": task["customer_id"],
                "customer_name": task.get("customer_name"),
                "customer_status": task.get("customer_status"),
                "opportunity_id": task.get("opportunity_id"),
                "opportunity_context": task.get("opportunity_context"),
                "action": task.get("action"),
                "due_date": task.get("due_date"),
                "kind": task.get("kind"),
                "priority": task.get("priority"),
                "is_send": bool(task.get("is_send")),
                "task_type": task.get("task_type"),
                "rule_version": task.get("rule_version"),
                "trigger_type": task.get("trigger_type"),
                "trigger_at": task.get("trigger_at"),
                "attempt_index": task.get("attempt_index"),
                "max_attempts": task.get("max_attempts"),
                "requires_approval": task.get("requires_approval"),
                "auto_policy": task.get("auto_policy"),
                "policy_json": task.get("policy_json"),
                "source_task_id": task.get("source_task_id"),
                "source_event_id": task.get("source_event_id"),
                "worker_state": task.get("worker_state"),
                "next_worker_at": task.get("next_worker_at"),
                "processing_state": task.get("processing_state"),
                "queue": bucket,
                "gate": TGS.current_gate(conn, task["id"]),
                "would_action": _would_action(cls["inferred_task_type"]),
                "approval_gate": (
                    _approval_gate_snapshot(conn, task["id"])
                    if bucket == "awaiting_approval"
                    else None
                ),
                "bounce_gate_snapshot": (
                    _bounce_gate_snapshot_from_note(task.get("note"))
                    if cls.get("inferred_task_type") == "bounce_recovery"
                    else None
                ),
                **cls,
            }
            buckets[bucket].append(item)
        ordered = []
        for name in QUEUE_BUCKETS:
            ordered.extend(buckets[name])
        if limit > 0:
            ordered = ordered[: min(int(limit), 1000)]
        return {
            "mode": WORKER_MODE,
            "rule_version": RULE_VERSION,
            "counts": {k: len(v) for k, v in buckets.items()},
            "total_open": sum(len(v) for v in buckets.values()),
            "items": ordered,
        }
    finally:
        if own:
            conn.close()



def _human_attention_category(task: dict, classification: dict) -> str | None:
    """Map only real P1.10 human gates; return None for generic backlog."""
    text = " ".join([
        str(task.get("action") or ""),
        str(task.get("note") or ""),
        str(classification.get("inference_reason") or ""),
    ]).lower()
    task_type = str(classification.get("inferred_task_type") or "")

    if task_type == "bounce_recovery":
        snapshot = _bounce_gate_snapshot_from_note(task.get("note"))
        if (
            snapshot
            and snapshot.get("stage") == "final_exhausted"
            and not (snapshot.get("candidate_contact_ids") or [])
        ):
            return None
        return "退信恢复人工门禁"
    if "【LinkedIn连接邀请等待】" in str(task.get("note") or ""):
        return "LinkedIn 连接状态检查"
    if LOS.task_note_ready(task) and _linkedin_action_requested(task):
        # A successfully AI-prepared LinkedIn task is a normal manual channel
        # action. Provenance text (Provider/AI) is not an Agent failure.
        return "LinkedIn 人工动作"
    if re.search(r"自动核验.*确认未发送|确认未发送.*重新安排|重新安排发送", text, flags=re.I):
        return "发送重排决定"
    if re.search(r"provider|\bai\b|codex|模型|生成失败|多轮失败|重试失败", text, flags=re.I):
        return "Agent 多轮失败"
    if task_type == "linkedin_manual" or _linkedin_action_requested(task):
        return "LinkedIn 人工动作"
    if task_type == "phone_manual" or re.search(r"电话|\bcall\b", text, flags=re.I):
        return "电话人工动作"
    if task_type == "web_form_manual" or re.search(r"官网.{0,8}表单|contact\s*form|web\s*form", text, flags=re.I):
        return "官网表单人工动作"
    if re.search(r"p1|发送风险|实发证据|sent[_ -]?state|dispatch|投递状态", text, flags=re.I):
        return "P1发送风险"
    if re.search(
        r"技术证据|证据不足|technical|规格|配方|cas\b|替代|等同|添加量|性能",
        text,
        flags=re.I,
    ):
        return "技术证据不足"
    if re.search(
        r"身份冲突|主体冲突|身份|主体|归属|联系人冲突|公司冲突|identity",
        text,
        flags=re.I,
    ):
        return "身份冲突"
    if (
        str(classification.get("inference_source") or "") == "rule:commercial_human"
        or re.search(r"报价|付款|payment|样品|sample|合同|签字|盖章", text, flags=re.I)
    ):
        return "商业决策"
    return None


def _human_work_presentation(task: dict, classification: dict, category: str) -> dict:
    """Translate internal human gates into a concrete operator checklist."""
    import retained_human_stop_reason as STOP
    saved_reason=STOP.presentation(task)
    if saved_reason:return saved_reason
    action = str(task.get("action") or "").strip()
    note = str(task.get("note") or "").strip()
    text = " ".join([action, note, str(classification.get("inference_reason") or "")])

    def detect_channels(value: str) -> list[str]:
        found = []
        for label, pattern in (
            ("官网表单", r"官网.{0,8}表单|contact\s*form|web\s*form"),
            ("LinkedIn", r"linkedin|领英"),
            ("电话", r"电话|\bcall\b"),
            ("WhatsApp", r"whatsapp|\bwa\b"),
            ("Email", r"email|邮件|邮箱"),
        ):
            if re.search(pattern, value, flags=re.I):
                found.append(label)
        return found

    action_channels = detect_channels(action)
    channel_options = detect_channels(text)

    manual_channel_choice = bool(
        re.search(r"人工.{0,8}渠道|渠道.{0,8}选择|选择.{0,8}渠道|人工触达", text, flags=re.I)
        or ("官网表单" in channel_options and "LinkedIn" in channel_options)
    )
    sent_verification = bool(
        category == "P1发送风险"
        or (
            not manual_channel_choice
            and re.search(
                r"缺少可靠.{0,8}(?:实发|发送)证据|waiting/no-reply|sent[_ -]?state|"
                r"核对.{0,8}(?:发送|投递)状态|是否真实发送|发送结果",
                text,
                flags=re.I,
            )
        )
    )

    if sent_verification:
        return {
            "work_type": "verify_send_result",
            "work_title": "需要核验发送结果",
            "work_instruction": (
                "先读取 Email/WhatsApp 传输端状态。确认已发送就补齐真实发送证据；"
                "确认未发送则进入安全重排检查，系统不会自动重发。"
            ),
            "stop_reason": "CRM 缺少能证明消息真实发出的可靠证据，为避免重复发送已停止自动处理。",
            "channel_options": channel_options,
            "action_kind": "p1_verify",
            "action_label": "核验发送结果",
        }
    if manual_channel_choice:
        selected_channels = action_channels or channel_options
        options = " / ".join([x for x in selected_channels if x != "Email"]) or "人工外部渠道"
        return {
            "work_type": "choose_outreach_channel",
            "work_title": "需要人工选择触达渠道",
            "work_instruction": (
                f"选择并执行：{options}。完成后在客户页点“记录结果”选择真实渠道结果；"
                "系统会自动写时间线并维护下一步。"
            ),
            "stop_reason": "当前没有可安全自动发送的渠道；系统不会自动提交官网表单、LinkedIn 或电话动作。",
            "channel_options": selected_channels,
            "action_kind": "open_customer",
            "action_label": "打开客户并执行",
        }
    if category == "LinkedIn 连接状态检查":
        return {
            "work_type": "manual_linkedin_check",
            "work_title": "需要检查 LinkedIn 连接状态",
            "work_instruction": "打开该联系人 LinkedIn：如果已接受连接，就发送卡片里的“通过后消息”并记录完成；如果仍未接受，不要重复发送邀请，继续等待。",
            "stop_reason": "当前系统不能自动读取个人 LinkedIn 的连接接受状态，因此只在到期时需要你人工看一次。",
            "channel_options": ["LinkedIn"],
            "action_kind": "open_customer",
            "action_label": "打开 LinkedIn 检查",
        }
    if category == "LinkedIn 人工动作":
        return {
            "work_type": "manual_linkedin",
            "work_title": "需要人工执行 LinkedIn",
            "work_instruction": "如果尚未连接：点「加为好友 / Connect」→「添加备注 / Add a note」，使用连接邀请备注；不要点会跳转 InMail/Premium 的「发消息」。如果已是一度联系人，再使用通过后消息。完成后回客户页点“记录结果”，不要再手工补时间线。",
            "stop_reason": "LinkedIn 未连接成员的普通私信通常会走 InMail/Premium；系统只准备连接邀请和通过后的消息，实际 LinkedIn 动作仍需人工完成。",
            "channel_options": ["LinkedIn"],
            "action_kind": "open_customer",
            "action_label": "打开客户并执行",
        }
    if category == "电话人工动作":
        return {
            "work_type": "manual_phone",
            "work_title": "需要人工电话联系",
            "work_instruction": "按待办要求完成电话联系；结束后在客户页点“记录结果”，选择接通/转介/无人接/拒绝/号码无效，系统自动维护下一步。",
            "stop_reason": "电话属于人工外部动作，系统不会自动拨打。",
            "channel_options": ["电话"],
            "action_kind": "open_customer",
            "action_label": "打开客户并执行",
        }
    if category == "官网表单人工动作":
        return {
            "work_type": "manual_web_form",
            "work_title": "需要人工提交官网表单",
            "work_instruction": "按卡片中的官网地址和建议内容人工提交；完成后只需选择“提交成功 / 表单不可用 / 提交失败”，系统会自动维护时间线和下一步。",
            "stop_reason": "官网表单属于人工外部动作，系统不会自动提交。",
            "channel_options": ["官网表单"],
            "action_kind": "open_customer",
            "action_label": "打开客户并执行",
        }
    if category == "身份冲突":
        return {
            "work_type": "verify_identity",
            "work_title": "需要人工确认联系人 / 身份",
            "work_instruction": "核对联系人是否属于该公司、角色是否正确；确认后再允许后续触达。",
            "stop_reason": "联系人或公司归属无法唯一确认，为避免联系错误对象已停止自动处理。",
            "channel_options": channel_options,
            "action_kind": "open_customer",
            "action_label": "打开客户核对",
        }
    if category == "发送重排决定":
        return {
            "work_type": "reschedule_send_decision",
            "work_title": "需要决定是否重新安排发送",
            "work_instruction": "系统已经确认上一条消息未实际发送。请决定是否重新准备一条待审批触达，或停止本次跟进。",
            "stop_reason": "发送事实已经由传输端自动核实，无需再人工查 Sent；系统不会自行重发。",
            "channel_options": channel_options,
            "action_kind": "open_customer",
            "action_label": "打开客户决定",
        }
    if category == "退信恢复人工门禁":
        return {
            "work_type": "bounce_recovery",
            "work_title": "需要处理退信后的替代渠道",
            "work_instruction": "核对退信地址，并确认新的有效邮箱、WhatsApp 或其他人工渠道后再继续。",
            "stop_reason": "原发送渠道已退信，系统不会猜测新地址或自动切换到未经确认的渠道。",
            "channel_options": channel_options,
            "action_kind": "open_customer",
            "action_label": "打开客户处理",
        }
    if category == "技术证据不足":
        return {
            "work_type": "technical_judgment",
            "work_title": "需要人工判断产品 / 技术证据",
            "work_instruction": "核对客户应用、产品牌号或技术证据；确认匹配后再继续生成对外内容。",
            "stop_reason": "现有证据不足以安全判断产品适配，系统不应自行猜测。",
            "channel_options": channel_options,
            "action_kind": "open_customer",
            "action_label": "打开客户判断",
        }
    if category == "Agent 多轮失败":
        return {
            "work_type": "agent_blocked",
            "work_title": "需要处理 Agent 无法继续的问题",
            "work_instruction": "查看客户资料和系统阻塞原因，补充缺失信息或决定停止/改用人工渠道。",
            "stop_reason": "Provider/Agent 多次尝试后仍无法在安全边界内完成下一步。",
            "channel_options": channel_options,
            "action_kind": "open_customer",
            "action_label": "打开客户处理",
        }
    if category == "Recovery 已耗尽 / 暂停待人工复核":
        return {
            "work_type": "recovery_exhausted",
            "work_title": "自动恢复已耗尽，需要人工决定",
            "work_instruction": "查看失败历史，决定补充证据、切换渠道或停止该待办。",
            "stop_reason": "自动恢复已达到安全重试上限，继续自动尝试可能造成错误或重复动作。",
            "channel_options": channel_options,
            "action_kind": "open_customer",
            "action_label": "打开客户决定",
        }
    return {
        "work_type": "business_judgment",
        "work_title": "需要人工商业判断",
        "work_instruction": action or "查看客户和待办内容，做出人工决定后记录结果。",
        "stop_reason": "该事项超出自动处理边界，需要人工确认。",
        "channel_options": channel_options,
        "action_kind": "open_customer",
        "action_label": "打开客户处理",
    }


def task_work_overview(
    *, conn=None, limit: int = 8, now: datetime.datetime | None = None,
) -> dict:
    """Read-only P1.10 Today-page summary; never runs or claims a Task."""
    own = conn is None
    conn = conn or get_conn()
    try:
        current = _now(now)
        today = current.strftime("%Y-%m-%d")
        capped = max(1, min(int(limit or 8), 50))
        queue = queue_snapshot(limit=1000, conn=conn, now=current)
        open_tasks = {t["id"]: t for t in _load_open_tasks(conn)}
        queue_by_id = {x["id"]: x for x in queue["items"]}

        waiting_ai = []
        human = []
        for task_id, task in open_tasks.items():
            classification = classify_task(task)
            # Retained-account autonomous research is owned by the dedicated
            # research worker, not the human/general task worker. Historical
            # 'human_only' is a no-execution safeguard, NOT a human assignment.
            # Preserve real escalations (needs_human) in the human list.
            if (str(task.get("task_type") or "") in {
                  "lanjing_existing_contact_replacement",
                  "lanjing_existing_country_research",
                  "lanjing_existing_entity_check",
                  "lanjing_existing_product_application_research",
                }
                and str(task.get("processing_state") or "") in {
                    "research_due","research_retry",
                    "contact_verify_cooldown",
                    "research_paused_no_new_evidence"}
                and str(task.get("worker_state") or "")!="needs_human"):
                continue
            qitem = queue_by_id.get(task_id) or {}
            text = " ".join([
                str(task.get("action") or ""),
                str(task.get("note") or ""),
            ])
            linkedin_prep_pending = _linkedin_action_requested(task) and not LOS.task_note_ready(task)
            provider_related = linkedin_prep_pending or bool(re.search(
                r"provider|\bai\b|codex|模型|个性化.*(?:生成|结果)|生成.*失败",
                text,
                flags=re.I,
            ))
            state = str(task.get("processing_state") or "idle")
            if (
                provider_related
                and state != "needs_human"
                and qitem.get("queue") != "awaiting_approval"
            ):
                waiting_ai.append({
                    "task_id": task_id,
                    "customer_id": task.get("customer_id"),
                    "customer_name": task.get("customer_name"),
                    "action": task.get("action"),
                    "processing_state": state,
                    "opportunity_context": task.get("opportunity_context"),
                })

            approval_gate = qitem.get("approval_gate") or {}
            recovery_gate = qitem.get("gate") or {}
            recovery_state = str((recovery_gate.get("recovery") or {}).get("state") or "")
            dedicated_gate_recovery = bool(
                recovery_gate
                and (
                    str(recovery_gate.get("gate_source") or "").startswith("agent_initial")
                    or "agent_source=prospect:" in str(task.get("note") or "")
                )
            )
            active_auto_recovery = bool(
                dedicated_gate_recovery and recovery_state in {"scheduled", "due"}
            )
            explicit_human_gate = (
                not active_auto_recovery
                and _hit(_task_text(task), r"agent停在人工门禁", r"人工门禁")
            )
            exhausted_recovery = bool(
                recovery_gate
                and (
                    recovery_gate.get("final_disposition") == "paused_manual_review"
                    or (
                        (recovery_gate.get("recovery") or {}).get("state")
                        == "exhausted"
                    )
                )
            )
            category = (
                None
                if active_auto_recovery else (
                    "Recovery 已耗尽 / 暂停待人工复核"
                    if exhausted_recovery
                    else (
                        "P1发送风险"
                        if approval_gate.get("state") in {
                            "dispatch_attention", "conflict_multiple_active_outboxes",
                        }
                        else _human_attention_category(task, classification)
                    )
                )
            )
            if (
                category
                and (
                    qitem.get("queue") == "needs_human"
                    or explicit_human_gate
                    or exhausted_recovery
                    or approval_gate.get("state") in {
                        "dispatch_attention", "conflict_multiple_active_outboxes",
                    }
                )
            ):
                execution_context = (
                    _linkedin_execution_context(conn, task)
                    if category == "LinkedIn 人工动作"
                    or "LinkedIn" in (_human_work_presentation(task, classification, category).get("channel_options") or [])
                    else {}
                )
                human.append({
                    "task_id": task_id,
                    "customer_id": task.get("customer_id"),
                    "customer_name": task.get("customer_name"),
                    "action": task.get("action"),
                    "note": task.get("note"),
                    "category": category,
                    "inferred_task_type": classification.get("inferred_task_type"),
                    "opportunity_context": task.get("opportunity_context"),
                    **_human_work_presentation(task, classification, category),
                    **execution_context,
                })

        recent = [
            dict(r) for r in conn.execute(
                """SELECT cl.*,
                          CASE
                            WHEN cl.entity='tasks' THEN t.customer_id
                            WHEN cl.entity='customers' THEN cl.entity_id
                            ELSE NULL
                          END AS customer_id,
                          COALESCE(tc.name,cc.name) AS customer_name,
                          CASE WHEN cl.entity='tasks' THEN cl.entity_id ELSE NULL END AS task_id
                   FROM change_log cl
                   LEFT JOIN tasks t
                     ON cl.entity='tasks' AND t.id=cl.entity_id
                   LEFT JOIN customers tc ON tc.id=t.customer_id
                   LEFT JOIN customers cc
                     ON cl.entity='customers' AND cc.id=cl.entity_id
                   WHERE cl.actor='task_worker'
                   ORDER BY cl.id DESC
                   LIMIT ?""",
                (capped,),
            ).fetchall()
        ]
        today_auto = conn.execute(
            """SELECT COUNT(DISTINCT entity_id)
               FROM change_log
               WHERE actor='task_worker' AND entity='tasks'
                 AND substr(IFNULL(changed_at,''),1,10)=?""",
            (today,),
        ).fetchone()[0]
        auto_paused = conn.execute(
            """SELECT COUNT(DISTINCT entity_id)
               FROM change_log
               WHERE actor='task_worker' AND entity='customers'
                 AND field='status' AND new_value='暂停'
                 AND substr(IFNULL(changed_at,''),1,10)=?""",
            (today,),
        ).fetchone()[0]

        approvals = [
            x for x in queue["items"]
            if (x.get("approval_gate") or {}).get("state") == "awaiting_approval"
        ]
        ai_related_states = {}
        for item in waiting_ai:
            state = str(item.get("processing_state") or "idle")
            ai_related_states[state] = ai_related_states.get(state, 0) + 1
        return {
            "date": today,
            "counts": {
                "today_auto": int(today_auto or 0),
                "waiting_ai": len(waiting_ai),
                "ai_related_open_tasks": len(waiting_ai),
                "ai_related_task_states": ai_related_states,
                "approval": len(approvals),
                "auto_paused": int(auto_paused or 0),
                "human": len(human),
            },
            "waiting_ai": waiting_ai[:capped],
            "approval": approvals[:capped],
            "human": human[:capped],
            "recent": recent,
            "queue_counts": queue["counts"],
            "total_open": queue["total_open"],
            "full_backlog_hidden_by_default": True,
        }
    finally:
        if own:
            conn.close()


def claim_task(
    conn, task_id: str, *, worker_id: str, run_id: str,
    lease_seconds: int = LEASE_SECONDS, now: datetime.datetime | None = None,
    allow_needs_human_recovery: bool = False,
) -> bool:
    """Atomically claim one open task; protected states require an explicit recovery lane."""
    current = _now(now)
    current_s = current.strftime("%Y-%m-%d %H:%M:%S")
    lease_s = (current + datetime.timedelta(seconds=max(60, lease_seconds))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    cur = conn.execute(
        """UPDATE tasks
           SET claimed_by=?,claimed_at=?,lease_until=?,last_run_id=?,
               processing_state='claimed',last_worker_at=?,updated_at=?
           WHERE id=? AND status='open'
             AND processing_state<>'awaiting_approval'
             AND processing_state<>'loop_frozen'
             AND processing_state<>'provider_paused'
             AND processing_state<>'prospect_draft_running'
             AND (?=1 OR processing_state<>'needs_human')
             AND (
               processing_state<>'deferred'
               OR (
                 NULLIF(next_worker_at,'') IS NOT NULL
                 AND next_worker_at<=?
               )
             )
             AND (
               lease_until IS NULL OR lease_until='' OR lease_until<=?
               OR claimed_by=?
             )""",
        (
            worker_id, current_s, lease_s, run_id,
            current_s, current_s, task_id, int(bool(allow_needs_human_recovery)),
            current_s, current_s, worker_id,
        ),
    )
    return cur.rowcount == 1


def release_task(
    conn, task_id: str, *, worker_id: str, run_id: str,
    state: str = "idle", now: datetime.datetime | None = None,
) -> bool:
    current_s = _now(now).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        """UPDATE tasks
           SET claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=?,
               processing_state=?,last_worker_at=?,updated_at=?
           WHERE id=? AND claimed_by=?""",
        (run_id, state, current_s, current_s, task_id, worker_id),
    )
    return cur.rowcount == 1


def _persist_classification_audit(
    conn, task_id: str, classification: dict, *, run_id: str,
    now: datetime.datetime | None = None,
) -> None:
    current_s = _now(now).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """UPDATE tasks SET
             inferred_task_type=?,inference_source=?,inference_confidence=?,
             inference_rule_version=?,last_run_id=?,last_worker_at=?,updated_at=?
           WHERE id=?""",
        (
            classification.get("inferred_task_type"),
            classification.get("inference_source"),
            float(classification.get("inference_confidence") or 0),
            classification.get("inference_rule_version") or RULE_VERSION,
            run_id, current_s, current_s, task_id,
        ),
    )


def _safe_mark_task_done(
    conn, task: dict, *, worker_id: str, run_id: str, reason: str,
) -> bool:
    """Close one claimed internal Task without creating any outbound/event."""
    done = now_str()
    cur = conn.execute(
        """UPDATE tasks SET
             status='done',done_at=?,updated_at=?,processing_state='done',
             claimed_by=NULL,claimed_at=NULL,lease_until=NULL,last_run_id=?,
             last_worker_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (done, done, run_id, done, task["id"], worker_id),
    )
    if cur.rowcount != 1:
        return False
    SV.log_change(
        conn, "tasks", task["id"], "status", "open", "done",
        reason=reason, actor="task_worker",
    )
    return True


def _has_active_dispatch_for_task(context: dict, task_id: str) -> bool:
    for row in (context.get("active_email_outbox") or []):
        if row.get("task_id") == task_id and str(row.get("status") or "") in {
            "scheduled", "sending",
        }:
            return True
    for row in (context.get("active_whatsapp_outbox") or []):
        if row.get("task_id") == task_id and str(row.get("status") or "") in {
            "scheduled", "sending", "awaiting_confirmation",
        }:
            return True
    return False


def _ensure_reply_review_from_event(conn, context: dict) -> dict:
    event = context.get("latest_reply_event")
    if not event:
        return {"created": False, "updated": False, "skipped": "missing_reply_event"}
    return IRTS.ensure_reply_review_task(
        conn,
        context["task"]["customer_id"],
        reply_event_id=event["id"],
        channel=event.get("channel") or "Email",
        subject=event.get("subject"),
        body=event.get("body"),
        reply_at_bj=event.get("occurred_at_bj"),
        actor="task_worker",
    )


SAFE_WRITE_ACTIONS = {
    "would_prepare_linkedin_manual",
    "would_close_superseded_first_touch",
    "would_close_wait_and_route_reply",
    "would_close_or_pause",
    "would_route_bounce_recovery",
    "would_research_bounce_recovery",
    "would_activate_bounce_fallback",
    "would_block_sent_state_uncertain",
    "would_pause_if_no_change",
    "would_pause_or_low_frequency",
    "would_review_then_pause_or_low_frequency",
    "would_roll_low_frequency_review",
    "would_research_contact",
    "would_research_channel_or_contact",
    "would_refresh_internal_review_contact",
    "would_re_score_internal_review_opportunity",
    "would_gate_internal_review_change",
    "would_internal_review",
    "would_execute_opportunity_stage_workflow",
}

_PAUSABLE_CUSTOMER_STATUSES = {"已发邮件", "已发WhatsApp", "已双渠道发送"}
LOW_FREQUENCY_DEFAULT_DAYS = max(
    7, int(os.getenv("CRM_TASK_WORK_LOW_FREQUENCY_DEFAULT_DAYS", "30"))
)
CONTACT_RESEARCH_RETRY_SCHEDULE = tuple(
    max(1, int(x)) for x in
    os.getenv("CRM_TASK_WORK_CONTACT_RESEARCH_RETRY_SCHEDULE", "1,3,7,30").split(",")
    if str(x).strip()
) or (1, 3, 7, 30)


def _task_bounce(conn, task: dict) -> dict | None:
    event_id = str(task.get("event_id") or "").strip()
    if event_id:
        row = conn.execute(
            """SELECT * FROM email_bounces
               WHERE event_id=? AND match_status IN ('applied','contact_only')
               ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC,id DESC
               LIMIT 1""",
            (event_id,),
        ).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        """SELECT * FROM email_bounces
           WHERE customer_id=? AND match_status IN ('applied','contact_only')
           ORDER BY COALESCE(bounced_at,updated_at,created_at) DESC,id DESC
           LIMIT 1""",
        (task.get("customer_id"),),
    ).fetchone()
    return dict(row) if row else None


def _verified_bounce_recovery_contact(conn, task: dict) -> tuple[dict | None, str | None]:
    bounce = _task_bounce(conn, task)
    if not bounce:
        return None, "missing_bounce_record"
    selection = EBS.select_accepted_fallback_email(
        conn,
        str(task.get("customer_id") or ""),
        str(bounce.get("recipient") or ""),
        preferred_contact_id=str(bounce.get("fallback_contact_id") or "") or None,
    )
    fallback = selection.get("contact")
    if fallback:
        return fallback, None
    return None, selection.get("status") or "no_accepted_email"


def _existing_bounce_recovery_task(conn, customer_id: str, bounce_id: str) -> dict | None:
    marker = f"来源退信：{bounce_id}"
    row = conn.execute(
        """SELECT * FROM tasks
           WHERE customer_id=? AND status='open'
             AND action LIKE '退信恢复:%'
             AND note LIKE ?
           ORDER BY id LIMIT 1""",
        (customer_id, f"%{marker}%"),
    ).fetchone()
    return dict(row) if row else None


def _ensure_bounce_recovery_task(conn, *, source_task: dict, bounce: dict) -> dict:
    existing = _existing_bounce_recovery_task(
        conn, source_task["customer_id"], bounce["id"]
    )
    if existing:
        return existing
    recovery_probe = {
        "customer_id": source_task["customer_id"],
        "event_id": bounce.get("event_id"),
    }
    fallback, fallback_error = _verified_bounce_recovery_contact(conn, recovery_probe)
    now = now_str()
    recipient = str(bounce.get("recipient") or "").strip()
    if fallback:
        action = (
            "退信恢复: 通过 email 向已核验备用联系人发送一封简短转介/原目的确认；"
            f"原退信邮箱 {recipient} 禁止使用"
        )
        kind = "follow_up"
        is_send = 1
        fallback_line = (
            f"备用联系人：{fallback.get('id')} / {fallback.get('email')}（已核验可发）"
        )
    else:
        action = (
            "退信恢复: 通过 email 核验备用联系人或官网替代邮箱；"
            f"原退信邮箱 {recipient} 禁止使用"
        )
        kind = "action"
        is_send = 0
        fallback_line = f"备用联系人状态：{fallback_error or '待研究'}"
    note = (
        "【Agent退信恢复】\n"
        f"来源待办：{source_task['id']}\n"
        f"来源退信：{bounce['id']}\n"
        f"来源事件：{bounce.get('event_id') or '未记录'}\n"
        f"退信地址：{recipient}\n"
        f"{fallback_line}\n"
        "原退信地址永久禁发；任何替代邮箱必须核验通过且明确解除禁发后，"
        "才允许生成 awaiting_approval 草稿。"
    )
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), source_task["customer_id"],
        action=action, due_date=now[:16], event_id=bounce.get("event_id"),
        kind=kind, priority=source_task.get("priority") or "B", note=note,
        is_send=is_send, task_type="bounce_recovery", trigger_type="bounce",
        trigger_at=now, max_attempts=2, requires_approval=True,
        auto_policy="prepare_referral" if fallback else "research_contact",
        policy={
            "on_reply": "analyze_reply",
            "on_bounce": "disable_bounced_contact",
            "on_no_contact": "research_contact",
            "after_max_attempts": "low_frequency",
            "channel": "email",
            "allow_channel_switch": False,
            "requires_approval": True,
        },
        source_task_id=source_task["id"],
        source_event_id=bounce.get("event_id"),
        next_worker_at=now[:16],
    )
    SV.log_change(
        conn, "tasks", tid, "status", None, "open",
        reason=f"General Task Worker：退信 {bounce['id']} 创建恢复待办",
        actor="task_worker",
    )
    return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())


def _explicit_pause_requested(task: dict) -> bool:
    action = str(task.get("action") or "")
    return _hit(
        action,
        r"暂停",
        r"安静收尾",
        r"不再主动(?:触达|联系)",
    )


def _explicit_low_frequency_requested(task: dict) -> bool:
    action = str(task.get("action") or "")
    return _hit(
        action,
        r"转低频",
        r"低频观察",
        r"低频维护",
        r"低频复核",
        r"降低频率",
        r"低频收尾",
    )


def _low_frequency_days(task: dict) -> int:
    if str(task.get("task_type") or "").strip():
        created = _dt(task.get("created_at"))
        due = _dt(task.get("due_date"))
        if created and due and due > created:
            days = max(1, round((due - created).total_seconds() / 86400))
            if 7 <= days <= 365:
                return days
        return LOW_FREQUENCY_DEFAULT_DAYS

    text = f"{task.get('action') or ''} {task.get('note') or ''}"
    matches = [
        int(m.group(1))
        for m in re.finditer(r"(?<!\d)(30|60|90)\s*天(?:后)?", text)
    ]
    return matches[-1] if matches else LOW_FREQUENCY_DEFAULT_DAYS


def _low_frequency_due(
    task: dict, *, now: datetime.datetime | None = None,
) -> str:
    current = _now(now)
    due = _dt(task.get("due_date"))
    base = max(current, due) if due else current
    return (base + datetime.timedelta(days=_low_frequency_days(task))).strftime(
        "%Y-%m-%d %H:%M"
    )


def _existing_low_frequency_task(conn, customer_id: str, source_task_id: str):
    marker = f"来源待办：{source_task_id}"
    return conn.execute(
        """SELECT * FROM tasks
           WHERE customer_id=? AND status='open' AND kind='waiting'
             AND action LIKE '低频复核%'
             AND note LIKE ?
           ORDER BY id LIMIT 1""",
        (customer_id, f"%{marker}%"),
    ).fetchone()


def _safe_move_to_low_frequency(
    conn, *, context: dict, facts: dict, worker_id: str, run_id: str,
    now: datetime.datetime | None = None,
) -> dict:
    task = context["task"]
    if not _explicit_low_frequency_requested(task):
        return {
            "executed": False,
            "action": "low_frequency_deferred",
            "reason": "low_frequency_not_explicit_in_task",
        }
    if _explicit_pause_requested(task):
        return {
            "executed": False,
            "action": "low_frequency_deferred",
            "reason": "explicit_pause_takes_precedence",
        }
    if any((
        facts.get("reply_exists"),
        facts.get("bounce_exists"),
        facts.get("new_contact_exists"),
        facts.get("new_opportunity_exists"),
        facts.get("new_user_input_exists"),
        facts.get("new_draft_exists"),
        facts.get("awaiting_approval"),
        _new_timeline_event_since_task(context),
    )):
        return {
            "executed": False,
            "action": "low_frequency_deferred",
            "reason": "new_customer_evidence_exists",
        }
    customer_status = str((context.get("customer") or {}).get("status") or "")
    active_opportunity = conn.execute(
        """SELECT 1 FROM sales_opportunities
           WHERE customer_id=? AND closed_at IS NULL LIMIT 1""",
        (task["customer_id"],),
    ).fetchone()
    if (
        customer_status in {"无效联系人", "不再开发"}
        or (customer_status in {"样品/报价中", "已回复"} and active_opportunity)
    ):
        return {
            "executed": False,
            "action": "low_frequency_deferred",
            "reason": "customer_status_requires_other_workflow",
        }

    existing = _existing_low_frequency_task(
        conn, task["customer_id"], task["id"]
    )
    due = _low_frequency_due(task, now=now)
    days = _low_frequency_days(task)
    if existing:
        new_task_id = existing["id"]
    else:
        low_note = (
            "【Agent低频维护】\n"
            f"来源待办：{task['id']}\n"
            f"复核周期：{days} 天\n"
            "仅内部复核，不自动联系客户；任何后续 Email/WhatsApp 仍需重新走审批。"
        )
        new_task_id = C.add_structured_task(
            conn, IdGen(conn, "tasks", "TSK"), task["customer_id"],
            action="低频复核：仅检查新回复、新采购/项目证据或新联系人；无新增价值则继续安静等待",
            due_date=due, kind="waiting", priority="C", note=low_note,
            is_send=0, task_type="low_frequency_review",
            trigger_type="due_at", trigger_at=due,
            requires_approval=False, auto_policy="low_frequency",
            policy={
                "on_reply": "analyze_reply",
                "after_max_attempts": "low_frequency",
                "channel": "any",
                "allow_channel_switch": False,
                "requires_approval": False,
            },
            source_task_id=task["id"], source_event_id=task.get("event_id"),
            next_worker_at=due,
        )

    closed = _safe_mark_task_done(
        conn, task, worker_id=worker_id, run_id=run_id,
        reason=f"General Task Worker：转低频维护，下一次内部复核 {due}",
    )
    if not closed:
        raise RuntimeError("task_changed_during_low_frequency_transition")
    return {
        "executed": True,
        "action": "moved_to_low_frequency",
        "next_task_id": new_task_id,
        "next_due_date": due,
        "interval_days": days,
        "customer_status_unchanged": True,
    }


def _new_timeline_event_since_task(context: dict) -> bool:
    task_created = _dt((context.get("task") or {}).get("created_at"))
    if not task_created:
        return True
    anchor_ids = {str(x.get("id")) for x in context.get("anchor_events") or [] if x.get("id")}
    for event in context.get("timeline") or []:
        if str(event.get("id") or "") in anchor_ids:
            continue
        occurred = _time_of(event, "occurred_at_bj", "created_at")
        if occurred and occurred > task_created:
            return True
    return False


def _safe_pause_customer_and_close_task(
    conn, *, context: dict, facts: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    customer = context["customer"]
    if not _explicit_pause_requested(task):
        return {
            "executed": False,
            "action": "pause_deferred",
            "reason": "pause_not_explicit_in_task",
        }
    if any((
        facts.get("reply_exists"),
        facts.get("bounce_exists"),
        facts.get("new_contact_exists"),
        facts.get("new_opportunity_exists"),
        facts.get("new_user_input_exists"),
        facts.get("new_draft_exists"),
        facts.get("awaiting_approval"),
        _new_timeline_event_since_task(context),
    )):
        return {
            "executed": False,
            "action": "pause_deferred",
            "reason": "new_customer_evidence_exists",
        }
    old_status = str(customer.get("status") or "")
    if old_status not in _PAUSABLE_CUSTOMER_STATUSES:
        return {
            "executed": False,
            "action": "pause_deferred",
            "reason": f"customer_status_not_pausable:{old_status}",
        }

    now = now_str()
    cur = conn.execute(
        """UPDATE customers SET status='暂停',updated_at=?
           WHERE id=? AND status=?""",
        (now, customer["id"], old_status),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "pause_deferred",
            "reason": "customer_changed_before_pause",
        }
    closed = _safe_mark_task_done(
        conn, task, worker_id=worker_id, run_id=run_id,
        reason="General Task Worker：明确无新变化分支，客户自动暂停",
    )
    if not closed:
        raise RuntimeError("task_changed_during_pause")
    SV.log_change(
        conn, "customers", customer["id"], "status", old_status, "暂停",
        reason=f"General Task Worker：Task {task['id']} 明确要求无新变化后暂停",
        actor="task_worker",
    )
    return {
        "executed": True,
        "action": "paused_customer_and_closed_task",
        "customer_status_before": old_status,
        "customer_status_after": "暂停",
    }


def _contact_research_attempt_no(task: dict) -> int:
    note = str(task.get("note") or "")
    # Count only the new audited format. Legacy 30-day entries (without 第N轮)
    # and Provider-unavailable retries must not advance the 1/3/7/30 ladder.
    completed = re.findall(r"【Agent联系人研究】[^\n]*：第\d+轮", note)
    return len(completed) + 1


def _contact_research_retry_days(task: dict, *, provider_review: dict | None = None) -> int:
    attempt_no = _contact_research_attempt_no(task)
    schedule = CONTACT_RESEARCH_RETRY_SCHEDULE
    days = schedule[min(max(0, attempt_no - 1), len(schedule) - 1)]
    review = provider_review or {}
    if (
        str(review.get("decision") or "") == "nonbuyer"
        and float(review.get("confidence") or 0) >= 0.85
        and review.get("evidence_refs")
    ):
        return max(days, 30)
    return days


def _reschedule_contact_research(
    conn, task: dict, *, worker_id: str, run_id: str, reason: str,
    provider_review: dict | None = None, provider_review_required: bool = False,
    now: datetime.datetime | None = None,
) -> dict:
    if provider_review_required and provider_review is None:
        return {
            "executed": False,
            "action": "research_reschedule_blocked",
            "reason": "provider_review_required_before_reschedule",
        }
    current = _now(now)
    due = _dt(task.get("due_date"))
    base = max(current, due) if due else current
    provider_error = str((provider_review or {}).get("provider_error") or "").strip()
    retry_days = 1 if provider_error else _contact_research_retry_days(
        task, provider_review=provider_review,
    )
    next_due = (
        base + datetime.timedelta(days=retry_days)
    ).strftime("%Y-%m-%d %H:%M")
    current_s = current.strftime("%Y-%m-%d %H:%M:%S")
    old_due = task.get("due_date")
    old_note = str(task.get("note") or "").rstrip()
    attempt_no = _contact_research_attempt_no(task)
    if provider_error:
        audit_line = (
            f"【Agent联系人研究-Provider待重试】{current_s}：官网研究={reason}；"
            f"Provider复核暂不可用/失败（{provider_error}），"
            f"{str((provider_review or {}).get('reason') or '').strip()[:260]}；"
            "1天后自动重试，本次不计入1/3/7/30渐进轮次。"
        )
    else:
        provider_text = ""
        if provider_review:
            provider_text = (
                f"；Provider复核={provider_review.get('decision') or 'uncertain'}"
                f"({float(provider_review.get('confidence') or 0):.2f})"
                f"，{str(provider_review.get('reason') or '').strip()[:300]}"
            )
        audit_line = (
            f"【Agent联系人研究】{current_s}：第{attempt_no}轮；{reason}{provider_text}；"
            f"{retry_days}天后自动重试。"
        )
    new_note = (old_note + "\n" + audit_line).strip()
    cur = conn.execute(
        """UPDATE tasks
           SET due_date=?,note=?,claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
               processing_state='idle',last_run_id=?,last_worker_at=?,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (
            next_due, new_note, run_id, current_s, current_s,
            task["id"], worker_id,
        ),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "research_reschedule_failed",
            "reason": "task_changed_before_reschedule",
        }
    SV.log_change(
        conn, "tasks", task["id"], "due_date", old_due, next_due,
        reason=f"General Task Worker：联系人研究顺延；{reason}",
        actor="task_worker",
    )
    return {
        "executed": True,
        "action": "rescheduled_contact_research",
        "next_due_date": next_due,
        "retry_days": retry_days,
        "research_attempt": attempt_no,
        "research_reason": reason,
        "provider_review": provider_review,
        "provider_review_required": provider_review_required,
        "provider_retry_pending": bool(provider_error),
    }


def _safe_research_contact(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    customer = context["customer"]
    if customer.get("excluded") or str(customer.get("status") or "") in {
        "不再开发", "无效联系人",
    }:
        return {
            "executed": False,
            "action": "research_blocked",
            "reason": "customer_not_researchable",
        }

    # The task claim and classification checkpoint are durable metadata.
    # Do not retain the writer during external website research.
    conn.commit()
    result = CRS.research_customer_contacts(conn, task["customer_id"])
    actionable_created = result.get("actionable_created_count")
    actionable_existing = result.get("actionable_existing_count")
    if actionable_created is None:
        actionable_created = result.get("created_count") or 0
    if actionable_existing is None:
        actionable_existing = 0
    if result.get("ok") and (int(actionable_created or 0) + int(actionable_existing or 0)) > 0:
        closed = _safe_mark_task_done(
            conn, task, worker_id=worker_id, run_id=run_id,
            reason=(
                "General Task Worker：官网联系人研究发现"
                f"{int(actionable_created or 0)}个新的、{int(actionable_existing or 0)}个已有的采购/R&D/管理或转介候选"
            ),
        )
        if not closed:
            raise RuntimeError("task_changed_during_contact_research")
        return {
            "executed": True,
            "action": "researched_contacts_found",
            "created_contact_ids": [
                x.get("id") for x in result.get("created") or [] if x.get("id")
            ],
            "created_count": int(result.get("created_count") or 0),
            "existing_count": int(result.get("existing_count") or 0),
            "conflict_count": int(result.get("conflict_count") or 0),
            "research_status": result.get("status"),
        }

    provider_review = None
    provider_review_required = bool(
        result.get("ok") and result.get("official_evidence")
    )
    if provider_review_required:
        # Ambiguous official-site research may not be deferred until Provider has
        # actually been attempted for this round. Provider failure is a separate
        # 1-day retry state and does not consume the 1/3/7/30 research ladder.
        # Candidate/evidence writes do not grant approval or send authority.
        # Persist them before the advisory provider call.
        conn.commit()
        provider_review = CRS.provider_review_customer_relevance(
            conn, task["customer_id"], result,
        )
    reason = (
        result.get("reason")
        or result.get("status")
        or "no_new_contact_found"
    )
    return _reschedule_contact_research(
        conn,
        task,
        worker_id=worker_id,
        run_id=run_id,
        reason=str(reason),
        provider_review=provider_review,
        provider_review_required=provider_review_required,
    )


def _accepted_transport_recipients(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        str(x.get("address") or "") for x in value
        if isinstance(x, dict) and str(x.get("status") or "").lower() == "accepted"
    ]


def _prior_transport_candidates(conn, task: dict) -> list[tuple[str, dict]]:
    cid = task.get("customer_id")
    cutoff = str(task.get("created_at") or now_str())
    text = _task_text(task)
    wants_email = bool(re.search(r"邮件|邮箱|email|首封", text, re.I))
    wants_wa = bool(re.search(r"whatsapp|\bwa\b", text, re.I))
    email_rows = [dict(r) for r in conn.execute(
        """SELECT * FROM email_outbox
           WHERE customer_id=? AND IFNULL(created_at,'')<=?
             AND status IN ('sent','sent_archive_failed','failed','sending','scheduled')
           ORDER BY COALESCE(sent_at,send_at_beijing,updated_at,created_at) DESC,id DESC
           LIMIT 3""",
        (cid, cutoff),
    ).fetchall()]
    wa_rows = [dict(r) for r in conn.execute(
        """SELECT * FROM whatsapp_outbox
           WHERE customer_id=? AND IFNULL(created_at,'')<=?
             AND status IN ('sent','failed','sending','scheduled','awaiting_confirmation')
           ORDER BY COALESCE(executed_at,send_at_beijing,updated_at,created_at) DESC,id DESC
           LIMIT 3""",
        (cid, cutoff),
    ).fetchall()]
    if wants_email and not wants_wa:
        return [("email", x) for x in email_rows]
    if wants_wa and not wants_email:
        return [("whatsapp", x) for x in wa_rows]
    combined = [("email", x) for x in email_rows] + [("whatsapp", x) for x in wa_rows]
    def key(item):
        _, row = item
        return str(row.get("sent_at") or row.get("executed_at") or row.get("send_at_beijing") or row.get("updated_at") or row.get("created_at") or "")
    return sorted(combined, key=key, reverse=True)


def _auto_probe_previous_transport(conn, context: dict) -> dict:
    """Read transport APIs before escalating missing-sent-state to a human.

    Never sends/retries/reschedules. It may only repair CRM from authoritative
    sent evidence, or report a terminal not-sent/uncertain result.
    """
    task = context["task"]
    attempts = []
    for kind, row in _prior_transport_candidates(conn, task):
        if kind == "email":
            remote = None
            error = None
            try:
                remote = PERSONAL_EMAIL.job(conn,row,row["id"])
                if str((remote or {}).get("status") or "").lower() == "not_found" and row.get("email_mcp_msgid"):
                    remote = PERSONAL_EMAIL.job(conn,row,row["email_mcp_msgid"])
            except EMC.EmailMCPError as exc:
                error = str(exc)
            remote_state = str((remote or {}).get("status") or "").lower()
            smtp_state = str((remote or {}).get("smtp_status") or row.get("smtp_status") or "").lower()
            accepted = _accepted_transport_recipients((remote or {}).get("recipient_results"))
            strong_sent = bool(
                remote_state in {"sent", "sent_archive_failed"}
                or smtp_state in {"sent", "partial"}
                or accepted
                or row.get("sent_at")
                or row.get("crm_event_id")
            )
            attempts.append({
                "kind": "email", "id": row["id"], "remote_state": remote_state or None,
                "smtp_status": smtp_state or None, "error": error,
            })
            if strong_sent:
                result = dict(remote or {})
                result.setdefault("external_id", row["id"])
                result.setdefault("status", "sent")
                result.setdefault("smtp_status", row.get("smtp_status") or "sent")
                result.setdefault("smtp_message_id", row.get("smtp_message_id"))
                result.setdefault("sent_at", row.get("sent_at"))
                result.setdefault("archive_status", row.get("archive_status"))
                applied = EMRS.apply_p1_authoritative_sent(
                    conn, row["id"], result, actor="task_worker_transport_probe"
                )
                return {
                    "conclusion": "confirmed_sent", "kind": "email", "id": row["id"],
                    "event_id": applied.get("event_id"), "attempts": attempts,
                }
            no_local_dispatch = not any((
                row.get("email_mcp_msgid"), row.get("smtp_message_id"), row.get("sent_at"), row.get("crm_event_id")
            ))
            if (
                remote_state in {"failed", "cancelled", "canceled"}
                and smtp_state not in {"sent", "partial"} and not accepted
            ) or (remote_state == "not_found" and no_local_dispatch):
                return {
                    "conclusion": "confirmed_not_sent", "kind": "email", "id": row["id"],
                    "attempts": attempts,
                }
        else:
            remote = None
            error = None
            try:
                remote = WSC.task_by_external(row["id"])
            except WSC.WhatsAppSchedulerError as exc:
                error = str(exc)
            bridge_state = str((remote or {}).get("state") or "").lower()
            ext_state = str((remote or {}).get("extension_status") or row.get("extension_status") or "").lower()
            attempts.append({
                "kind": "whatsapp", "id": row["id"], "bridge_state": bridge_state or None,
                "extension_status": ext_state or None, "error": error,
            })
            strong_sent = bool(
                bridge_state == "sent" or ext_state == "sent" or row.get("sent_event_id")
                or str(row.get("status") or "").lower() == "sent"
            )
            history = None
            if not strong_sent and str(row.get("status") or "").lower() == "awaiting_confirmation":
                history = WRS._cached_history_evidence(row)
                strong_sent = bool(history.get("matches") or [])
            if strong_sent:
                sent_at = (
                    WRS._bj_from_ms((remote or {}).get("executed_at"))
                    or row.get("executed_at") or row.get("send_at_beijing") or now_str()
                )
                applied = WRS._apply_sent_resolution(
                    conn, row, sent_at=sent_at,
                    source="General Task Worker 自动传输核验",
                    reason="WA Scheduler/Extension/历史证据确认已真实发送；仅回写状态，不重发。",
                    actor="task_worker_transport_probe",
                    evidence={"bridge": remote or {}, "history": history or {}},
                )
                return {
                    "conclusion": "confirmed_sent", "kind": "whatsapp", "id": row["id"],
                    "event_id": applied.get("sent_event_id"), "attempts": attempts,
                }
            if bridge_state in {"failed", "missed", "cancelled", "canceled"} or ext_state in {"failed", "missed", "cancelled", "canceled"}:
                return {
                    "conclusion": "confirmed_not_sent", "kind": "whatsapp", "id": row["id"],
                    "attempts": attempts,
                }
    return {"conclusion": "uncertain", "attempts": attempts}


_CADENCE_SENT_RETRY_MARKER = "【周期实发核验待重试】"
_CADENCE_SENT_RETRY_DELAYS = (1, 3, 7)


def _cadence_sent_history_probe(conn, context: dict) -> dict:
    """Try read-only Sent-mail evidence for a cadence source event.

    Old CRM events may predate Email MCP durable outbox IDs.  For those rows we
    search Sent by the event's exact contact email and accept only a date-near
    match.  This confirms prior contact without sending or creating a draft.
    """
    import multi_sales_email_policy as PERSONAL_POLICY
    # This legacy probe lacks an immutable source-event mailbox id; it must
    # not query Alex for another employee or use absence as proof of no send.
    if PERSONAL_POLICY.multi_mode_enabled():
        return {"conclusion":"uncertain","reason":"source_event_mailbox_unverified"}
    task = context["task"]
    if not _is_cadence_task(task):
        return {"conclusion": "not_applicable"}
    source_id = str(task.get("source_event_id") or "").strip()
    event = next(
        (dict(x) for x in (context.get("anchor_events") or []) if str(x.get("id") or "") == source_id),
        None,
    )
    if not event or str(event.get("channel") or "").lower() != "email":
        return {"conclusion": "uncertain", "reason": "no_email_source_event"}
    contact_id = str(event.get("contact_id") or "").strip()
    contact = next(
        (dict(x) for x in (context.get("contacts") or []) if str(x.get("id") or "") == contact_id),
        None,
    )
    email = _imap_search_value((contact or {}).get("email") or "").lower()
    if not email or "@" not in email:
        return {"conclusion": "uncertain", "reason": "source_contact_email_missing"}
    event_at = _dt(event.get("occurred_at_bj") or event.get("created_at"))
    if not event_at:
        return {"conclusion": "uncertain", "reason": "source_event_time_missing"}
    try:
        result = EMC.history_search(
            folder="Sent", criterion=f'TO "{email}"', limit=50,
        )
    except EMC.EmailMCPError as exc:
        return {
            "conclusion": "uncertain", "reason": "email_history_unavailable",
            "error": str(exc), "recipient": email,
        }
    matches = []
    target_date = event_at.date()
    for raw in result.get("items") or []:
        item = dict(raw)
        to_value = item.get("to") or []
        if isinstance(to_value, str):
            to_value = [to_value]
        addresses = [str(x or "").strip().lower() for x in to_value]
        if email not in addresses:
            continue
        try:
            item_date = datetime.date.fromisoformat(str(item.get("date") or "")[:10])
        except ValueError:
            continue
        if abs((item_date - target_date).days) <= 1:
            matches.append(item)
    if not matches:
        return {
            "conclusion": "uncertain", "reason": "no_sent_history_match",
            "recipient": email, "searched": True,
        }
    match = sorted(matches, key=lambda x: str(x.get("date") or ""))[0]
    message_id = str(match.get("message_id") or "").strip() or None
    old_message_id = event.get("message_id")
    old_outcome = event.get("outcome")
    outcome = old_outcome or "Email MCP Sent 历史检索确认邮件已发送"
    conn.execute(
        "UPDATE events SET message_id=COALESCE(message_id,?),outcome=? WHERE id=?",
        (message_id, outcome, event["id"]),
    )
    if message_id and message_id != old_message_id:
        SV.log_change(
            conn, "events", event["id"], "message_id", old_message_id, message_id,
            reason="General Task Worker：Email MCP Sent 历史检索自动确认旧发送证据",
            actor="task_worker_transport_probe",
        )
    if outcome != old_outcome:
        SV.log_change(
            conn, "events", event["id"], "outcome", old_outcome, outcome,
            reason="General Task Worker：Email MCP Sent 历史检索自动确认旧发送证据",
            actor="task_worker_transport_probe",
        )
    return {
        "conclusion": "confirmed_sent", "kind": "email_history",
        "event_id": event["id"], "recipient": email,
        "message_id": message_id, "matches": len(matches),
    }


def _cadence_sent_retry_count(note: str | None) -> int:
    return str(note or "").count(_CADENCE_SENT_RETRY_MARKER)


def _defer_cadence_sent_state_uncertain(
    conn, *, context: dict, worker_id: str, run_id: str, probe: dict,
) -> dict:
    task = context["task"]
    attempt = _cadence_sent_retry_count(task.get("note")) + 1
    if attempt > len(_CADENCE_SENT_RETRY_DELAYS):
        due = (_now() + datetime.timedelta(days=30)).strftime("%Y-%m-%d %H:%M")
        low_note = (
            "【Agent低频维护】\n"
            f"来源待办：{task['id']}\n"
            "历史实发证据已由系统自动复核多次，仍无法唯一确认；为避免重复触达，转30天低频内部复核。\n"
            "仅内部复核，不自动联系客户；任何后续 Email/WhatsApp 仍需重新走审批。"
        )
        new_task_id = C.add_structured_task(
            conn, IdGen(conn, "tasks", "TSK"), task["customer_id"],
            action="低频复核：系统继续检查历史实发/新回复/新采购证据；证据不足时保持安静等待",
            due_date=due, kind="waiting", priority="C", note=low_note,
            is_send=0, task_type="low_frequency_review",
            trigger_type="due_at", trigger_at=due,
            requires_approval=False, auto_policy="low_frequency",
            policy={
                "on_reply": "analyze_reply",
                "after_max_attempts": "low_frequency",
                "channel": "any",
                "allow_channel_switch": False,
                "requires_approval": False,
            },
            source_task_id=task["id"], source_event_id=task.get("source_event_id"),
            next_worker_at=due,
        )
        closed = _safe_mark_task_done(
            conn, task, worker_id=worker_id, run_id=run_id,
            reason="General Task Worker：历史实发证据连续自动核验仍不确定；为避免重复触达，转30天低频内部复核",
        )
        if not closed:
            raise RuntimeError("task_changed_during_cadence_sent_state_low_frequency")
        NS.resolve_notification(conn, f"task-worker-sent-state:{task['id']}")
        return {
            "executed": True,
            "action": "cadence_sent_state_moved_to_low_frequency",
            "next_task_id": new_task_id,
            "next_worker_at": due,
            "transport_probe": probe,
            "approved": False, "scheduled": False, "sent": False,
        }

    days = _CADENCE_SENT_RETRY_DELAYS[attempt - 1]
    retry_at = (_now() + datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    marker = (
        f"{_CADENCE_SENT_RETRY_MARKER}第{attempt}次：自动查询历史实发证据仍不确定；"
        f"{days}天后由系统再次核验，不转人工、不生成草稿、不发送。"
    )
    old_note = str(task.get("note") or "").rstrip()
    new_note = (old_note + "\n" + marker).strip()
    conn.execute(
        "UPDATE tasks SET note=?,next_worker_at=?,updated_at=? WHERE id=? AND claimed_by=?",
        (new_note, retry_at, now_str(), task["id"], worker_id),
    )
    NS.resolve_notification(conn, f"task-worker-sent-state:{task['id']}")
    released = release_task(
        conn, task["id"], worker_id=worker_id, run_id=run_id, state="idle"
    )
    if not released:
        raise RuntimeError("task_changed_during_cadence_sent_state_retry")
    SV.log_change(
        conn, "tasks", task["id"], "processing_state", "claimed", "idle",
        reason=f"General Task Worker：周期待办历史实发证据仍不确定；自动延后{days}天复核，不转人工",
        actor="task_worker",
    )
    return {
        "executed": True,
        "action": "cadence_sent_state_retry_deferred",
        "retry_attempt": attempt,
        "next_worker_at": retry_at,
        "transport_probe": probe,
        "approved": False, "scheduled": False, "sent": False,
    }


def reconcile_sent_state_gates(conn, *, limit: int = 200) -> dict:
    """Re-open old human gates that now have transport-confirmed send/reply evidence."""
    rows = conn.execute(
        """SELECT t.id FROM tasks t
           JOIN crm_notifications n ON n.dedupe_key='task-worker-sent-state:' || t.id
           WHERE t.status='open' AND t.processing_state='needs_human' AND n.is_resolved=0
           ORDER BY t.updated_at,t.id LIMIT ?""",
        (max(1, min(int(limit or 200), 500)),),
    ).fetchall()
    recovered = []
    for row in rows:
        task_id = row["id"]
        context = load_task_context(conn, task_id)
        if _is_cadence_task(context["task"]):
            old = conn.execute(
                "SELECT processing_state,note FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            obsolete = "【自动核验仍不确定】已查询 Email MCP / WhatsApp Scheduler，但发送状态仍无唯一可靠结论；仅此情况需要人工核验发送结果。"
            corrected = "【策略修正】周期任务历史实发证据若仍不确定，改由系统自动重试核验，不再要求人工确认。"
            new_note = str(old["note"] or "").replace(obsolete, corrected)
            conn.execute(
                """UPDATE tasks SET processing_state='idle',next_worker_at=NULL,note=?,
                          claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=?
                   WHERE id=?""",
                (new_note, now_str(), task_id),
            )
            NS.resolve_notification(conn, f"task-worker-sent-state:{task_id}")
            SV.log_change(
                conn, "tasks", task_id, "processing_state", old["processing_state"], "idle",
                reason="周期待办发送证据核验改由系统自动重试，不再要求人工确认",
                actor="task_worker",
            )
            recovered.append({"task_id": task_id, "event_id": None, "cadence_auto_retry": True})
            continue
        classification = classify_task(context["task"])
        facts = evaluate_task_facts(context, classification)
        if facts.get("sent_state_missing"):
            continue
        event_id = facts.get("inferred_prior_event_id")
        if not event_id and facts.get("inferred_prior_email_id"):
            hit = conn.execute(
                "SELECT crm_event_id FROM email_outbox WHERE id=?",
                (facts["inferred_prior_email_id"],),
            ).fetchone()
            event_id = hit["crm_event_id"] if hit else None
        if not event_id and facts.get("inferred_prior_whatsapp_id"):
            hit = conn.execute(
                "SELECT sent_event_id FROM whatsapp_outbox WHERE id=?",
                (facts["inferred_prior_whatsapp_id"],),
            ).fetchone()
            event_id = hit["sent_event_id"] if hit else None
        old = conn.execute("SELECT processing_state,sent_event_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        conn.execute(
            """UPDATE tasks SET processing_state='idle',sent_event_id=COALESCE(sent_event_id,?),
                      claimed_by=NULL,claimed_at=NULL,lease_until=NULL,updated_at=? WHERE id=?""",
            (event_id, now_str(), task_id),
        )
        NS.resolve_notification(conn, f"task-worker-sent-state:{task_id}")
        SV.log_change(
            conn, "tasks", task_id, "processing_state", old["processing_state"], "idle",
            reason=f"自动传输/回复证据已足够，解除人工发送核验门禁；来源={facts.get('sent_evidence_source') or 'reply'}",
            actor="task_worker",
        )
        recovered.append({"task_id": task_id, "event_id": event_id, "facts": facts})
    return {"checked": len(rows), "recovered": recovered, "recovered_count": len(recovered)}


def _safe_gate_sent_state_uncertain(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    customer = context["customer"]
    probe = _auto_probe_previous_transport(conn, context)
    if probe.get("conclusion") == "confirmed_sent":
        event_id = probe.get("event_id")
        conn.execute(
            "UPDATE tasks SET sent_event_id=COALESCE(sent_event_id,?),updated_at=? WHERE id=?",
            (event_id, now_str(), task["id"]),
        )
        NS.resolve_notification(conn, f"task-worker-sent-state:{task['id']}")
        released = release_task(
            conn, task["id"], worker_id=worker_id, run_id=run_id, state="idle"
        )
        if released:
            SV.log_change(
                conn, "tasks", task["id"], "processing_state", "claimed", "idle",
                reason=f"General Task Worker：已通过 {probe.get('kind')} 传输端自动确认历史真实发送，不再要求人工核验",
                actor="task_worker",
            )
        return {
            "executed": bool(released), "action": "auto_verified_prior_send",
            "transport_probe": probe, "event_id": event_id,
        }
    if probe.get("conclusion") == "confirmed_not_sent":
        # A transport-specific terminal not-sent result remains actionable fact;
        # cadence handling below only changes the unresolved/unknown case.
        notice = NS.upsert_notification(
            conn,
            dedupe_key=f"task-worker-sent-state:{task['id']}",
            kind="task_worker_gap", severity="warning",
            title="系统已确认历史消息未发送，需要重新安排",
            body=(
                f"客户：{customer.get('name') or customer.get('id')}；待办：{task['id']}。"
                f"系统已自动查询 {probe.get('kind')} 传输端，并确认对应历史消息未实际发送。"
                "无需人工核验发送事实；请只决定是否重新准备/审批一次新的触达。系统不会自动重发。"
            ),
            customer_id=task.get("customer_id"),
        )
        marker = "【系统自动核验】传输端已确认上一条消息未发送；无需人工核验发送事实，仅需决定是否重新安排发送。"
        if marker not in str(task.get("note") or ""):
            conn.execute(
                "UPDATE tasks SET note=?,updated_at=? WHERE id=?",
                ((str(task.get("note") or "").rstrip() + "\n" + marker).strip(), now_str(), task["id"]),
            )
        released = release_task(
            conn, task["id"], worker_id=worker_id, run_id=run_id, state="needs_human"
        )
        return {
            "executed": bool(released), "action": "confirmed_not_sent_needs_reschedule_decision",
            "notification_id": notice.get("id"), "transport_probe": probe,
        }
    if _is_cadence_task(task):
        history_probe = _cadence_sent_history_probe(conn, context)
        if history_probe.get("conclusion") == "confirmed_sent":
            event_id = history_probe.get("event_id")
            conn.execute(
                "UPDATE tasks SET sent_event_id=COALESCE(sent_event_id,?),next_worker_at=NULL,updated_at=? WHERE id=?",
                (event_id, now_str(), task["id"]),
            )
            NS.resolve_notification(conn, f"task-worker-sent-state:{task['id']}")
            released = release_task(
                conn, task["id"], worker_id=worker_id, run_id=run_id, state="idle"
            )
            if released:
                SV.log_change(
                    conn, "tasks", task["id"], "processing_state", "claimed", "idle",
                    reason="General Task Worker：Email MCP Sent 历史检索已自动确认周期任务发送锚点",
                    actor="task_worker",
                )
            return {
                "executed": bool(released),
                "action": "auto_verified_prior_send_history",
                "transport_probe": history_probe,
                "event_id": event_id,
            }
        combined_probe = dict(probe)
        combined_probe["history_probe"] = history_probe
        return _defer_cadence_sent_state_uncertain(
            conn, context=context, worker_id=worker_id, run_id=run_id,
            probe=combined_probe,
        )

    unresolved_marker = "【自动核验仍不确定】已查询 Email MCP / WhatsApp Scheduler，但发送状态仍无唯一可靠结论；仅此情况需要人工核验发送结果。"
    if unresolved_marker not in str(task.get("note") or ""):
        conn.execute(
            "UPDATE tasks SET note=?,updated_at=? WHERE id=?",
            ((str(task.get("note") or "").rstrip() + "\n" + unresolved_marker).strip(), now_str(), task["id"]),
        )
    notice = NS.upsert_notification(
        conn,
        dedupe_key=f"task-worker-sent-state:{task['id']}",
        kind="task_worker_gap",
        severity="warning",
        title="待办缺少可靠实发证据",
        body=(
            f"客户：{customer.get('name') or customer.get('id')}；"
            f"待办：{task['id']}。当前 waiting/no-reply 条件依赖历史实发，"
            "系统已先检查 CRM 已同步证据，并尝试查询 Email MCP / WhatsApp Scheduler；"
            "仍无法得到唯一可靠结论（例如传输端不可用、证据冲突或没有可关联历史 Outbox）。"
            "系统未关闭待办、未生成草稿、未发送；只有这种仍不确定的情况才需要人工核验。"
        ),
        customer_id=task.get("customer_id"),
    )
    released = release_task(
        conn, task["id"], worker_id=worker_id, run_id=run_id,
        state="needs_human",
    )
    if not released:
        return {
            "executed": False,
            "action": "sent_state_gate_failed",
            "reason": "task_changed",
            "notification_id": notice.get("id"),
        }
    SV.log_change(
        conn, "tasks", task["id"], "processing_state",
        "claimed", "needs_human",
        reason="General Task Worker：waiting/no-reply 缺少可靠实发证据，转人工核验",
        actor="task_worker",
    )
    return {
        "executed": True,
        "action": "gated_sent_state_uncertain",
        "notification_id": notice.get("id"),
    }


def _gate_internal_review_change(
    conn, *, context: dict, worker_id: str, run_id: str,
    reason: str, details: str = "",
) -> dict:
    task = context["task"]
    customer = context.get("customer") or {}
    body = (
        f"客户：{customer.get('name') or task['customer_id']}；"
        f"内部复核待办：{task['id']}。{reason}。"
    )
    if details:
        body += " " + details.strip()
    body += " 系统不会在该变化未经确认时自动暂停客户，也不会自动外发。"
    notice = NS.upsert_notification(
        conn,
        dedupe_key=f"task-worker-internal-review-change:{task['id']}",
        kind="internal_review_change",
        severity="info",
        title="内部复核发现新变化",
        body=body,
        customer_id=task["customer_id"],
    )
    released = release_task(
        conn, task["id"], worker_id=worker_id, run_id=run_id,
        state="needs_human",
    )
    if not released:
        return {
            "executed": False,
            "action": "internal_review_gate_failed",
            "reason": "task_changed",
            "notification_id": notice.get("id"),
        }
    SV.log_change(
        conn, "tasks", task["id"], "processing_state",
        "claimed", "needs_human",
        reason=f"General Task Worker：internal_review 检测到新变化；{reason}",
        actor="task_worker",
    )
    return {
        "executed": True,
        "action": "gated_internal_review_change",
        "notification_id": notice.get("id"),
    }


def _append_internal_review_note(
    conn, *, task: dict, worker_id: str, text: str,
) -> dict | None:
    before = dict(task)
    old_note = str(task.get("note") or "").rstrip()
    marker = text.strip()
    if marker and marker in old_note:
        return task
    new_note = (old_note + "\n" + marker).strip()
    now = now_str()
    cur = conn.execute(
        """UPDATE tasks
           SET note=?,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (new_note, now, task["id"], worker_id),
    )
    if cur.rowcount != 1:
        return None
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
    after = dict(row) if row else {}
    SV.log_changes(
        conn, "tasks", task["id"], before, after,
        reason="General Task Worker：internal_review 自动写入只读事实核验结果",
        actor="task_worker",
    )
    return after


def _internal_review_date_marker(text: str) -> tuple[int, int] | None:
    match = re.search(
        r"(?<!\d)(1[0-2]|0?[1-9])[.月/\-](3[01]|[12]\d|0?[1-9])(?:日)?",
        text,
    )
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _imap_search_value(value: str) -> str:
    return re.sub(r"[\r\n\\\"]+", "", str(value or "").strip())[:200]


def _internal_review_email_history(conn, context: dict) -> dict:
    import multi_sales_email_policy as PERSONAL_POLICY
    if PERSONAL_POLICY.multi_mode_enabled():
        return {"available":False,"searched":False,
                "reason":"multi_account_history_requires_mailbox_attribution",
                "items":[],"errors":[]}
    task = context["task"]
    cid = task["customer_id"]
    customer_row = conn.execute(
        "SELECT domain FROM customers WHERE id=?", (cid,)
    ).fetchone()
    domain = _imap_search_value(customer_row["domain"] if customer_row else "")
    emails = []
    for contact in context.get("contacts") or []:
        email = _imap_search_value(contact.get("email") or "")
        if email and "@" in email:
            emails.append(email.lower())
    emails = list(dict.fromkeys(emails))[:8]

    queries: list[tuple[str, str, str]] = []
    for email in emails:
        queries.append(("Sent", f'TO "{email}"', f"to:{email}"))
        queries.append(("INBOX", f'FROM "{email}"', f"from:{email}"))
    if domain:
        queries.append(("Sent", f'TEXT "{domain}"', f"domain:{domain}"))
        queries.append(("INBOX", f'TEXT "{domain}"', f"domain:{domain}"))

    if not queries:
        return {
            "available": True,
            "searched": False,
            "reason": "no_contact_email_or_domain",
            "items": [],
            "errors": [],
        }

    items = []
    errors = []
    successes = 0
    seen: set[tuple[str, str]] = set()
    for folder, criterion, source in queries:
        try:
            result = EMC.history_search(
                folder=folder, criterion=criterion, limit=50
            )
        except EMC.EmailMCPError as exc:
            errors.append({
                "folder": folder, "criterion": criterion, "error": str(exc),
            })
            continue
        successes += 1
        for raw in result.get("items") or []:
            item = dict(raw)
            if source.startswith("domain:"):
                wanted_domain = source.split(":", 1)[1].lower().lstrip("@")
                header_addresses = []
                for field in ("from", "to", "cc"):
                    value = item.get(field) or []
                    if isinstance(value, str):
                        value = [value]
                    header_addresses.extend(str(x or "").strip().lower() for x in value)
                if not any(
                    addr.endswith("@" + wanted_domain)
                    for addr in header_addresses if addr
                ):
                    continue
            key = (str(item.get("folder") or folder), str(item.get("uid") or ""))
            if not key[1] or key in seen:
                continue
            seen.add(key)
            item["folder"] = key[0]
            item["match_source"] = source
            items.append(item)

    text = _task_text(task)
    marker = _internal_review_date_marker(text)
    target_hits = []
    if marker:
        mmdd = f"{marker[0]:02d}-{marker[1]:02d}"
        target_hits = [
            x for x in items
            if str(x.get("date") or "")[5:10] == mmdd
        ]
    years = sorted({
        str(x.get("date") or "")[:4]
        for x in (target_hits if marker else items)
        if re.match(r"^\d{4}-\d{2}-\d{2}$", str(x.get("date") or ""))
    })
    sent = [x for x in items if str(x.get("folder") or "").lower() != "inbox"]
    inbound = [x for x in items if str(x.get("folder") or "").lower() == "inbox"]
    return {
        "available": successes > 0,
        "searched": True,
        "queries": len(queries),
        "successful_queries": successes,
        "errors": errors,
        "items": items,
        "sent_count": len(sent),
        "inbound_count": len(inbound),
        "date_marker": (
            {"month": marker[0], "day": marker[1]} if marker else None
        ),
        "target_date_hits": target_hits,
        "target_years": years,
    }


def _internal_review_email_note(evidence: dict) -> str:
    now = now_str()
    if not evidence.get("searched"):
        return (
            f"【Agent内部核验】{now}：Email MCP 历史检索未执行；"
            f"原因={evidence.get('reason') or 'unknown'}。"
        )
    target = evidence.get("date_marker")
    target_text = ""
    if target:
        years = evidence.get("target_years") or []
        target_text = (
            f"；目标日期 {int(target['month']):02d}-{int(target['day']):02d} "
            f"命中 {len(evidence.get('target_date_hits') or [])} 封，"
            f"年份={','.join(years) if years else '未发现'}"
        )
    examples = []
    for item in (evidence.get("target_date_hits") or evidence.get("items") or [])[:5]:
        examples.append(
            f"{item.get('folder')}/{item.get('date') or '?'}"
            f"/{item.get('subject') or '(无主题)'}"
            f"/uid={item.get('uid')}"
        )
    return (
        f"【Agent内部核验】{now}：Email MCP 只读历史检索完成；"
        f"Sent证据 {int(evidence.get('sent_count') or 0)} 封，"
        f"INBOX证据 {int(evidence.get('inbound_count') or 0)} 封"
        f"{target_text}。"
        + (f" 样例：{'；'.join(examples)}。" if examples else "")
    )


def _safe_internal_review(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    text = _task_text(task)
    wants_email_history = bool(re.search(
        r"邮件|邮箱|email|mail|收发证据|收发记录|邮件年份|往来记录|历史邮件",
        text,
        re.I,
    ))
    wants_contact_research = bool(re.search(
        r"具体法人|采购部门|采购团队|采购负责人|采购/R&D|联系人|负责人",
        text,
        re.I,
    ))

    evidence = None
    current_task = task
    if wants_email_history:
        evidence = _internal_review_email_history(conn, context)
        if not evidence.get("available"):
            return {
                "executed": False,
                "action": "internal_review_deferred",
                "reason": "email_mcp_history_unavailable",
                "errors": evidence.get("errors") or [],
            }
        current_task = _append_internal_review_note(
            conn,
            task=current_task,
            worker_id=worker_id,
            text=_internal_review_email_note(evidence),
        )
        if not current_task:
            return {
                "executed": False,
                "action": "internal_review_note_failed",
                "reason": "task_changed",
            }

    if wants_contact_research:
        routed = _transition_internal_review_task(
            conn,
            task=current_task,
            worker_id=worker_id,
            run_id=run_id,
            action=(
                "核实具体法人及采购部门/采购负责人；"
                "邮件历史证据已由 Agent 自动核验"
                if wants_email_history
                else "核实具体法人及采购部门/采购负责人"
            ),
            kind="action",
            is_send=0,
            note_append=(
                "【Agent internal_review 路由】内部证据核验阶段已完成；"
                "下一轮由 contact_research 自动继续官网/联系人研究。"
            ),
        )
        if not routed:
            return {
                "executed": False,
                "action": "internal_review_route_failed",
                "reason": "task_changed",
            }
        return {
            "executed": True,
            "action": "routed_internal_review_to_contact_research",
            "email_evidence": evidence,
            "created_outbox": False,
        }

    closed = _safe_mark_task_done(
        conn,
        current_task,
        worker_id=worker_id,
        run_id=run_id,
        reason=(
            "General Task Worker：internal_review 已自动完成内部事实核验；"
            "未生成任何客户外发"
        ),
    )
    return {
        "executed": closed,
        "action": "completed_internal_review" if closed else "internal_review_close_failed",
        "email_evidence": evidence,
        "created_outbox": False,
    }


def _transition_internal_review_task(
    conn, *, task: dict, worker_id: str, run_id: str,
    action: str, kind: str, is_send: int, note_append: str,
    opportunity_id: str | None = None,
) -> dict | None:
    before = dict(task)
    now = now_str()
    note = str(task.get("note") or "").rstrip()
    note = (note + "\n" + note_append.strip()).strip()
    cur = conn.execute(
        """UPDATE tasks
           SET opportunity_id=COALESCE(?,opportunity_id),
               action=?,kind=?,is_send=?,note=?,processing_state='idle',
               claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
               last_run_id=?,last_worker_at=?,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (
            opportunity_id, action, kind, int(is_send), note, run_id, now, now,
            task["id"], worker_id,
        ),
    )
    if cur.rowcount != 1:
        return None
    after_row = conn.execute(
        "SELECT * FROM tasks WHERE id=?", (task["id"],)
    ).fetchone()
    after = dict(after_row) if after_row else {}
    SV.log_changes(
        conn, "tasks", task["id"], before, after,
        reason="General Task Worker：internal_review 检测到变化后路由下一工作流",
        actor="task_worker",
    )
    return after


def _changed_internal_review_opportunities(context: dict) -> list[dict]:
    task_created = _dt((context.get("task") or {}).get("created_at"))
    evidence_candidate_ids = {
        str(x.get("candidate_id"))
        for x in context.get("recent_source_evidence") or []
        if x.get("candidate_id")
    }
    out = []
    for opp in context.get("active_opportunities") or []:
        changed_at = _dt(opp.get("updated_at") or opp.get("created_at"))
        if (
            task_created is None
            or (changed_at and changed_at >= task_created)
            or str(opp.get("source_candidate_id") or "") in evidence_candidate_ids
        ):
            out.append(opp)
    return out


def _safe_re_score_internal_review_opportunity(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    candidate_ids = {
        str(x.get("candidate_id"))
        for x in context.get("recent_source_evidence") or []
        if x.get("candidate_id")
    }
    changed_opportunities = _changed_internal_review_opportunities(context)
    candidate_ids.update(
        str(x.get("source_candidate_id"))
        for x in changed_opportunities
        if x.get("source_candidate_id")
    )

    scores = []
    for candidate_id in sorted(candidate_ids):
        row = conn.execute(
            "SELECT id FROM prospect_candidates WHERE id=? AND crm_customer_id=?",
            (candidate_id, task["customer_id"]),
        ).fetchone()
        if not row:
            continue
        score = PSS.recalculate(conn, candidate_id)
        scores.append({
            "candidate_id": candidate_id,
            "total_score": score.get("total_score"),
            "grade": score.get("grade"),
            "score_version": score.get("score_version"),
        })

    recommendations = []
    for opp in changed_opportunities:
        recommendation = OPS.next_best_action(conn, opp["id"])
        recommendations.append({
            "opportunity_id": opp["id"],
            "title": opp.get("title"),
            "stage": opp.get("stage"),
            "source_candidate_id": opp.get("source_candidate_id"),
            "next_best_action": recommendation,
        })

    prepare = next(
        (
            item for item in recommendations
            if (item.get("next_best_action") or {}).get("action") == "prepare_outreach"
            and not (item.get("next_best_action") or {}).get("blocked")
        ),
        None,
    )
    if prepare:
        opp = next(
            x for x in changed_opportunities
            if x["id"] == prepare["opportunity_id"]
        )
        note_append = (
            "【Agent internal_review 变化路由】\n"
            f"来源商机：{opp['id']}\n"
            f"agent_source=opportunity:{opp['id']}\n"
            "agent_channel=auto\n"
            "V3 next_best_action=prepare_outreach\n"
            "该 Task 仅进入 P1-07 的待审批草稿准备链路；"
            "当前步骤不创建 Outbox、不批准、不排程、不发送。"
        )
        transitioned = _transition_internal_review_task(
            conn,
            task=task,
            worker_id=worker_id,
            run_id=run_id,
            action=(
                f"首轮开发：根据新商机 {opp.get('title') or opp['id']} "
                "准备待审批触达草稿；禁止自动发送"
            ),
            kind="action",
            is_send=1,
            note_append=note_append,
            opportunity_id=opp["id"],
        )
        if not transitioned:
            return {
                "executed": False,
                "action": "opportunity_route_failed",
                "reason": "task_changed",
            }
        NS.resolve_notification(
            conn, f"task-worker-internal-review-change:{task['id']}"
        )
        return {
            "executed": True,
            "action": "routed_opportunity_to_p1_07",
            "opportunity_id": opp["id"],
            "scores": scores,
            "recommendations": recommendations,
            "created_outbox": False,
        }

    research_contact = next(
        (
            item for item in recommendations
            if (item.get("next_best_action") or {}).get("action") == "research_contact"
            and not (item.get("next_best_action") or {}).get("blocked")
        ),
        None,
    )
    if research_contact:
        opp_id = research_contact["opportunity_id"]
        transitioned = _transition_internal_review_task(
            conn,
            task=task,
            worker_id=worker_id,
            run_id=run_id,
            action=f"继续寻找采购/R&D联系人；来源商机 {opp_id}",
            kind="action",
            is_send=0,
            note_append=(
                "【Agent internal_review 变化路由】\n"
                f"来源商机：{opp_id}\n"
                "V3 next_best_action=research_contact；下一轮复用现有官网联系人研究。"
            ),
            opportunity_id=opp_id,
        )
        if not transitioned:
            return {
                "executed": False,
                "action": "opportunity_route_failed",
                "reason": "task_changed",
            }
        return {
            "executed": True,
            "action": "routed_opportunity_to_contact_research",
            "opportunity_id": opp_id,
            "scores": scores,
            "recommendations": recommendations,
        }

    actionable = next(
        (
            item for item in recommendations
            if not (item.get("next_best_action") or {}).get("blocked")
            and (item.get("next_best_action") or {}).get("action") in OTS.ACTION_SPECS
        ),
        None,
    )
    if actionable:
        opp_id = actionable["opportunity_id"]
        closed = _safe_mark_task_done(
            conn, task, worker_id=worker_id, run_id=run_id,
            reason=(
                "General Task Worker：internal_review 已完成商机重评分；"
                f"下一动作 {(actionable.get('next_best_action') or {}).get('action')} "
                "交由 V3 Opportunity Task Materializer"
            ),
        )
        if not closed:
            return {"executed": False, "action": "opportunity_materialize_failed", "reason": "task_changed"}
        materialized = OTS.materialize_opportunity(
            conn, opp_id, actor="task_worker"
        )
        return {
            "executed": True,
            "action": "materialized_opportunity_stage_task",
            "opportunity_id": opp_id,
            "scores": scores,
            "recommendations": recommendations,
            "materialized": materialized,
            "created_outbox": False,
        }

    if scores or recommendations:
        details = []
        if scores:
            details.append(
                "已重算 Prospect Score：" + "；".join(
                    f"{x['candidate_id']}={x.get('total_score')}({x.get('grade')})"
                    for x in scores
                )
            )
        if recommendations:
            details.append(
                "V3 下一动作：" + "；".join(
                    f"{x['opportunity_id']}→"
                    f"{(x.get('next_best_action') or {}).get('action') or 'none'}"
                    for x in recommendations
                )
            )
        result = _gate_internal_review_change(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
            reason="新来源证据/商机已完成重评分，但下一步需要业务判断",
            details=" ".join(details),
        )
        result["scores"] = scores
        result["recommendations"] = recommendations
        return result

    return _gate_internal_review_change(
        conn,
        context=context,
        worker_id=worker_id,
        run_id=run_id,
        reason="检测到新来源证据/商机，但没有可安全自动推进的活动商机",
    )


def _safe_refresh_internal_review_contact(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    pending = [
        c for c in context.get("contacts") or []
        if str(c.get("source") or "").startswith("Agent官网研究:")
        and str(c.get("verify_result") or "") == "待核验"
        and bool(c.get("is_do_not_send"))
    ]
    if pending:
        return _gate_internal_review_change(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
            reason="发现新的官网联系人候选，但仍处于待核验/禁发门禁",
            details="候选联系人：" + "；".join(
                f"{c.get('id')} / {c.get('email') or c.get('phone') or c.get('whatsapp') or '无可用渠道'}"
                for c in pending
            ),
        )

    if context.get("active_opportunities"):
        return _safe_re_score_internal_review_opportunity(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    verified = [
        c for c in context.get("contacts") or []
        if c.get("verified_at")
        and str(c.get("verify_result") or "") == "通过"
        and not c.get("is_do_not_send")
    ]
    return _gate_internal_review_change(
        conn,
        context=context,
        worker_id=worker_id,
        run_id=run_id,
        reason="发现已核验的新联系人，但当前没有 active opportunity 可用于自动决定下一触达",
        details="已核验联系人：" + "；".join(
            f"{c.get('id')} / {c.get('email') or c.get('phone') or c.get('whatsapp') or '无可用渠道'}"
            for c in verified
        ),
    )


def _safe_route_bounce_recovery(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    bounce = context.get("task_bounce") or context.get("latest_bounce")
    if not bounce or bounce.get("match_status") not in {"applied", "contact_only"}:
        return {
            "executed": False,
            "action": "bounce_route_deferred",
            "reason": "missing_reliable_bounce_record",
        }
    if not bounce.get("event_id"):
        return {
            "executed": False,
            "action": "bounce_route_deferred",
            "reason": "bounce_event_missing",
        }

    recovery = _ensure_bounce_recovery_task(
        conn, source_task=task, bounce=bounce
    )
    closed = _safe_mark_task_done(
        conn, task, worker_id=worker_id, run_id=run_id,
        reason=f"General Task Worker：真实退信 {bounce['id']} 使原 no-reply/follow-up 条件失效",
    )
    if not closed:
        raise RuntimeError("task_changed_during_bounce_route")
    return {
        "executed": True,
        "action": "routed_to_bounce_recovery",
        "bounce_id": bounce["id"],
        "recovery_task_id": recovery["id"],
        "recovery_is_send": bool(recovery.get("is_send")),
    }


def _bounce_gate_snapshot_from_note(note: str | None) -> dict | None:
    for line in reversed(str(note or "").splitlines()):
        if not line.startswith(BOUNCE_GATE_SNAPSHOT_PREFIX):
            continue
        try:
            value = json.loads(line[len(BOUNCE_GATE_SNAPSHOT_PREFIX):])
        except (TypeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None
    return None


def _bounce_recovery_evidence_fingerprint(
    conn, task: dict, bounce: dict | None = None,
) -> str:
    cid = str(task.get("customer_id") or "")
    bounce = bounce or _task_bounce(conn, task)
    contacts = [
        dict(r) for r in conn.execute(
            """SELECT id,email,phone,whatsapp,is_do_not_send,email_mx,
                      verify_result,email_status,is_primary,is_fallback,
                      source,verified_at
               FROM contacts WHERE customer_id=? ORDER BY id""",
            (cid,),
        ).fetchall()
    ]
    prospects = [
        dict(r) for r in conn.execute(
            """SELECT pc.id,pc.candidate_id,pc.phone,pc.whatsapp,
                      pc.wa_lookup_status,pc.verification_status,
                      pc.source_type,pc.wa_checked_at,pc.updated_at
               FROM prospect_contacts pc
               JOIN prospect_candidates p ON p.id=pc.candidate_id
               WHERE p.crm_customer_id=?
               ORDER BY pc.candidate_id,pc.id""",
            (cid,),
        ).fetchall()
    ]
    customer = conn.execute(
        "SELECT domain,updated_at FROM customers WHERE id=?", (cid,)
    ).fetchone()
    payload = {
        "customer": dict(customer) if customer else None,
        "bounce": {
            "id": (bounce or {}).get("id"),
            "recipient": (bounce or {}).get("recipient"),
            "fallback_contact_id": (bounce or {}).get("fallback_contact_id"),
        },
        "contacts": contacts,
        "prospect_contacts": prospects,
    }
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _bounce_recovery_resume_evidence(conn, task: dict) -> dict:
    bounce = _task_bounce(conn, task)
    if not bounce:
        return {"ready": False, "reason": "missing_bounce_record"}
    email = EBS.select_accepted_fallback_email(
        conn,
        str(task.get("customer_id") or ""),
        str(bounce.get("recipient") or ""),
        preferred_contact_id=str(bounce.get("fallback_contact_id") or "") or None,
    )
    if email.get("contact"):
        return {
            "ready": True,
            "channel": "email",
            "contact_id": email["contact"].get("id"),
            "rule": email.get("rule"),
        }
    wa = EBS.select_accepted_whatsapp_candidate(
        conn, str(task.get("customer_id") or "")
    )
    if wa.get("contact"):
        return {
            "ready": True,
            "channel": "whatsapp",
            "contact_id": wa["contact"].get("id"),
            "rule": wa.get("rule"),
            "evidence": wa.get("evidence"),
        }
    return {
        "ready": False,
        "reason": "no_new_accepted_channel",
        "email_status": email.get("status"),
        "whatsapp_status": wa.get("status"),
    }


def _build_bounce_gate_snapshot(
    conn, *, task: dict, bounce: dict | None, reason: str,
    candidate_ids: list[str], stage: str,
    research_summary: dict | None = None,
) -> dict:
    cid = str(task.get("customer_id") or "")
    bounced = str((bounce or {}).get("recipient") or "")
    email = EBS.select_accepted_fallback_email(
        conn, cid, bounced,
        preferred_contact_id=str((bounce or {}).get("fallback_contact_id") or "") or None,
    )
    general = EBS.select_official_general_email_candidate(conn, cid, bounced)
    business = EBS.select_official_business_email_candidate(conn, cid, bounced)
    wa = EBS.select_accepted_whatsapp_candidate(conn, cid)
    phone_candidates = PWL.bounce_lookup_candidates(conn, cid)
    return {
        "version": BOUNCE_GATE_VERSION,
        "stage": stage,
        "reason": reason,
        "candidate_contact_ids": list(dict.fromkeys(candidate_ids)),
        "evidence_fingerprint": _bounce_recovery_evidence_fingerprint(
            conn, task, bounce
        ),
        "layers": {
            "accepted_email": {
                "status": email.get("status"),
                "candidate_count": int(email.get("candidate_count") or 0),
                "candidate_ids": email.get("candidate_ids") or [],
            },
            "official_general_email": {
                "status": general.get("status"),
                "candidate_count": int(general.get("candidate_count") or 0),
                "candidate_ids": general.get("candidate_ids") or [],
            },
            "official_business_email": {
                "status": business.get("status"),
                "candidate_count": int(business.get("candidate_count") or 0),
                "candidate_ids": business.get("candidate_ids") or [],
            },
            "accepted_whatsapp": {
                "status": wa.get("status"),
                "candidate_count": int(wa.get("candidate_count") or 0),
                "candidate_ids": wa.get("candidate_ids") or [],
            },
            "official_phone_wa_lookup": {
                "status": (
                    "eligible_not_checked"
                    if phone_candidates else "no_eligible_not_checked_phone"
                ),
                "candidate_count": len(phone_candidates),
                "candidate_ids": [
                    str(x.get("formal_contact_id") or "")
                    for x in phone_candidates
                    if x.get("formal_contact_id")
                ],
            },
            "official_site_research": research_summary or {
                "status": "not_reached"
            },
        },
        "resume_when": [
            "accepted_email_available",
            "accepted_whatsapp_available",
            "research_candidate_verified_and_sendable",
        ],
    }


def _set_bounce_gate_snapshot(
    conn, task: dict, snapshot: dict, *, actor: str = "task_worker",
) -> str:
    marker = BOUNCE_GATE_SNAPSHOT_PREFIX + json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    old_note = str(task.get("note") or "")
    lines = [
        line for line in old_note.splitlines()
        if not line.startswith(BOUNCE_GATE_SNAPSHOT_PREFIX)
    ]
    new_note = "\n".join([*lines, marker]).strip()
    if new_note != old_note:
        conn.execute(
            "UPDATE tasks SET note=?,updated_at=? WHERE id=? AND status='open'",
            (new_note, now_str(), task["id"]),
        )
        SV.log_change(
            conn, "tasks", task["id"], "note", old_note, new_note,
            reason="General Task Worker：持久化退信恢复 Agent Gate 结构化快照",
            actor=actor,
        )
    return new_note


def _gate_bounce_recovery(
    conn, *, task: dict, worker_id: str, run_id: str,
    bounce: dict | None, reason: str, candidate_ids: list[str] | None = None,
    stage: str = "intermediate",
    research_summary: dict | None = None,
) -> dict:
    candidate_ids = candidate_ids or []
    snapshot = _build_bounce_gate_snapshot(
        conn,
        task=task,
        bounce=bounce,
        reason=reason,
        candidate_ids=candidate_ids,
        stage=stage,
        research_summary=research_summary,
    )
    _set_bounce_gate_snapshot(conn, task, snapshot)
    gate_type = TGS.classify_reason(
        reason,
        channel=(
            "whatsapp" if stage in {"accepted_whatsapp", "phone_to_whatsapp", "whatsapp"}
            else "email"
        ),
        attempts=int(task.get("attempt_index") or 0),
        max_attempts=(
            int(task.get("max_attempts"))
            if task.get("max_attempts") is not None else None
        ),
    )
    if not gate_type:
        gate_type = "no_contact" if not candidate_ids else "no_valid_email"
    TGS.upsert_gate(
        conn,
        task_id=task["id"],
        gate_type=gate_type,
        gate_source=f"bounce_recovery:{stage}",
        evidence={
            "reason": reason,
            "stage": stage,
            "candidate_contact_ids": candidate_ids,
            "bounce_id": (bounce or {}).get("id"),
            "bounce_recipient": (bounce or {}).get("recipient"),
            "gate_snapshot": snapshot,
        },
        actor="task_worker",
    )
    if stage == "final_exhausted" and not candidate_ids:
        # No usable replacement channel is not a human job. The Worker already
        # checked accepted email, official general/business email, WhatsApp,
        # eligible phones and official-site research. Keep the recovery alive
        # as an automatic evidence re-check with bounded backoff instead of
        # pushing a meaningless "please find another address" card to the user.
        current = _now()
        attempt_no = int(task.get("attempt_index") or 0) + 1
        max_attempts = max(1, int(task.get("max_attempts") or 2))
        retry_days = 7 if attempt_no < max_attempts else 30
        retry_at = current + datetime.timedelta(days=retry_days)
        existing_due = _dt(task.get("due_date"))
        if existing_due and existing_due > retry_at:
            retry_at = existing_due
        retry_s = retry_at.strftime("%Y-%m-%d %H:%M")
        current_s = current.strftime("%Y-%m-%d %H:%M:%S")
        row = conn.execute(
            "SELECT note FROM tasks WHERE id=?", (task["id"],)
        ).fetchone()
        note_now = str(row["note"] if row else task.get("note") or "").rstrip()
        audit_line = (
            f"【退信恢复自动等待】{current_s}：系统已自动检查邮箱/WhatsApp/官网替代渠道，"
            f"当前无可安全使用的新渠道；无需人工处理。{retry_days}天后自动复核；"
            "若期间发现新联系人/新渠道会提前恢复自动流程，任何外发仍需人工审批。"
        )
        new_note = note_now if audit_line in note_now else (note_now + "\n" + audit_line).strip()
        cur = conn.execute(
            """UPDATE tasks
               SET processing_state='idle',attempt_index=?,due_date=?,next_worker_at=?,
                   note=?,claimed_by=NULL,claimed_at=NULL,lease_until=NULL,
                   last_run_id=?,last_worker_at=?,updated_at=?
               WHERE id=? AND status='open' AND claimed_by=?""",
            (
                attempt_no, retry_s, retry_s, new_note,
                run_id, current_s, current_s, task["id"], worker_id,
            ),
        )
        if cur.rowcount != 1:
            return {
                "executed": False,
                "action": "bounce_auto_retry_failed",
                "reason": "task_changed",
            }
        NS.resolve_notification(
            conn, f"task-worker-bounce-recovery:{task['id']}"
        )
        SV.log_change(
            conn, "tasks", task["id"], "processing_state",
            task.get("processing_state"), "idle",
            reason=(
                "General Task Worker：退信替代渠道已自动核验完毕且无可用结果；"
                f"无需人工，{retry_days}天后自动复核"
            ),
            actor="task_worker",
        )
        return {
            "executed": True,
            "action": "bounce_recovery_auto_wait",
            "candidate_contact_ids": [],
            "gate_stage": stage,
            "gate_snapshot": snapshot,
            "next_worker_at": retry_s,
            "retry_days": retry_days,
            "research_attempt": attempt_no,
            "low_frequency": attempt_no >= max_attempts,
            "requires_human": False,
            "approved": False,
            "scheduled": False,
            "sent": False,
        }
    customer = conn.execute(
        "SELECT name FROM customers WHERE id=?", (task["customer_id"],)
    ).fetchone()
    body = (
        f"客户：{customer['name'] if customer else task['customer_id']}；"
        f"退信恢复待办：{task['id']}。"
        f"原退信地址：{(bounce or {}).get('recipient') or '未记录'}。"
        f"{reason}。"
    )
    if candidate_ids:
        body += (
            f" 已发现待核验联系人：{', '.join(candidate_ids)}。"
            "请先核验邮箱归属/MX，并在确认正确后明确解除禁发、设为 fallback；"
            "之后本 recovery Task 会重新进入可执行队列。"
        )
    else:
        body += (
            " 当前没有可直接使用的 accepted email / general / business / WhatsApp / 官网电话渠道；已完成一次官网新联系人研究。研究结果只能作为待核验候选，核验通过前禁止外发。"
        )
    dedupe_key = f"task-worker-bounce-recovery:{task['id']}"
    existing_notice = conn.execute(
        "SELECT * FROM crm_notifications WHERE dedupe_key=?",
        (dedupe_key,),
    ).fetchone()
    if (
        existing_notice
        and not bool(existing_notice["is_resolved"])
        and str(existing_notice["body"] or "") == body
    ):
        notice = dict(existing_notice)
    else:
        notice = NS.upsert_notification(
            conn,
            dedupe_key=dedupe_key,
            kind="bounce_recovery_gate",
            severity="warning",
            title="退信恢复需要人工确认替代联系人",
            body=body,
            customer_id=task["customer_id"],
            bounce_id=(bounce or {}).get("id"),
        )
    released = release_task(
        conn, task["id"], worker_id=worker_id, run_id=run_id,
        state="needs_human",
    )
    if not released:
        return {
            "executed": False,
            "action": "bounce_gate_failed",
            "reason": "task_changed",
            "notification_id": notice.get("id"),
        }
    SV.log_change(
        conn, "tasks", task["id"], "processing_state",
        "claimed", "needs_human",
        reason="General Task Worker：退信恢复完成新联系人研究后进入人工门禁",
        actor="task_worker",
    )
    return {
        "executed": True,
        "action": "gated_bounce_recovery",
        "notification_id": notice.get("id"),
        "candidate_contact_ids": candidate_ids,
        "gate_stage": stage,
        "gate_snapshot": snapshot,
    }


def _activate_bounce_recovery_whatsapp(
    conn, *, task: dict, bounce: dict | None, fallback: dict,
    worker_id: str, run_id: str, evidence: dict | None = None,
) -> dict:
    now = now_str()
    recipient = (bounce or {}).get("recipient") or "未知"
    whatsapp = str(fallback.get("whatsapp") or "").strip()
    action = (
        "退信恢复: 通过 WhatsApp 向已确认备用联系人发送一条简短转介/原目的确认；"
        f"原退信邮箱 {recipient} 禁止使用"
    )
    wa_line = (
        f"WhatsApp备用联系人：{fallback.get('id')} / {whatsapp}（accepted）"
    )
    old_note = str(task.get("note") or "")
    new_note, replaced = re.subn(
        r"WhatsApp备用联系人：[^\n]*",
        wa_line,
        old_note,
        count=1,
    )
    if not replaced:
        new_note = (old_note.rstrip() + "\n" + wa_line).strip()
    activation_line = (
        f"【Agent退信恢复】{now}：accepted WhatsApp 已确认；"
        "本 Task 仅切换为 WhatsApp 可准备状态，不创建 outbox，"
        "后续草稿仍必须 awaiting_approval，禁止自动批准/排程/发送。"
    )
    if activation_line not in new_note:
        new_note = (new_note.rstrip() + "\n" + activation_line).strip()

    policy_json = task.get("policy_json")
    requires_approval = 1
    if str(task.get("task_type") or "").strip():
        snap = TRP.policy_snapshot(policy_json)
        policy = dict(snap.get("policy") or {}) if snap.get("valid") else {}
        policy.update({
            "channel": "whatsapp",
            "allow_channel_switch": False,
            "requires_approval": True,
        })
        policy_json = TRP.policy_to_json(policy)

    cur = conn.execute(
        """UPDATE tasks SET kind='follow_up',is_send=1,action=?,note=?,
                  auto_policy='prepare_whatsapp',policy_json=?,
                  requires_approval=?,
                  processing_state='idle',claimed_by=NULL,claimed_at=NULL,
                  lease_until=NULL,last_run_id=?,last_worker_at=?,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (
            action, new_note, policy_json, requires_approval,
            run_id, now, now, task["id"], worker_id,
        ),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "bounce_whatsapp_activation_failed",
            "reason": "task_changed",
        }

    SV.log_change(
        conn, "tasks", task["id"], "auto_policy",
        task.get("auto_policy"), "prepare_whatsapp",
        reason=f"General Task Worker：退信恢复已确认 accepted WhatsApp {whatsapp}",
        actor="task_worker",
    )
    if bounce and bounce.get("id") and bounce.get("fallback_contact_id") != fallback.get("id"):
        conn.execute(
            "UPDATE email_bounces SET fallback_contact_id=?,updated_at=? WHERE id=?",
            (fallback.get("id"), now, bounce["id"]),
        )
        SV.log_change(
            conn, "email_bounces", bounce["id"], "fallback_contact_id",
            bounce.get("fallback_contact_id"), fallback.get("id"),
            reason="P3.1 退信恢复确认 accepted WhatsApp",
            actor="task_worker",
        )
    TGS.resolve_gate(
        conn, task["id"],
        reason=f"accepted WhatsApp fallback ready: {whatsapp}",
        actor="task_worker",
    )
    NS.resolve_notification(
        conn, f"task-worker-bounce-recovery:{task['id']}"
    )
    return {
        "executed": True,
        "action": "bounce_whatsapp_ready",
        "channel": "whatsapp",
        "fallback_contact_id": fallback["id"],
        "fallback_whatsapp": whatsapp,
        "accepted_whatsapp_rule": EBS.ACCEPTED_WHATSAPP_RULE_VERSION,
        "accepted_whatsapp_evidence": evidence or {},
    }


def _activate_bounce_recovery_fallback(
    conn, *, task: dict, bounce: dict | None, fallback: dict,
    worker_id: str, run_id: str,
) -> dict:
    now = now_str()
    recipient = (bounce or {}).get("recipient") or "未知"
    action = (
        "退信恢复: 通过 email 向已核验备用联系人发送一封简短转介/原目的确认；"
        f"原退信邮箱 {recipient} 禁止使用"
    )
    verified_line = (
        f"备用联系人：{fallback.get('id')} / {fallback.get('email')}（已核验可发）"
    )
    old_note = str(task.get("note") or "")
    new_note, replaced = re.subn(
        r"备用联系人(?:状态)?：[^\n]*",
        verified_line,
        old_note,
        count=1,
    )
    if not replaced:
        new_note = (old_note.rstrip() + "\n" + verified_line).strip()
    activation_line = (
        f"【Agent退信恢复】{now}：替代邮箱已通过核验并明确允许用于 fallback；"
        "本 Task 仅允许生成 awaiting_approval，不得自动批准/排程/发送。"
    )
    if activation_line not in new_note:
        new_note = (new_note.rstrip() + "\n" + activation_line).strip()

    cur = conn.execute(
        """UPDATE tasks SET kind='follow_up',is_send=1,action=?,note=?,
                  processing_state='idle',claimed_by=NULL,claimed_at=NULL,
                  lease_until=NULL,last_run_id=?,last_worker_at=?,updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (action, new_note, run_id, now, now, task["id"], worker_id),
    )
    if cur.rowcount != 1:
        return {
            "executed": False,
            "action": "bounce_fallback_activation_failed",
            "reason": "task_changed",
        }
    SV.log_change(
        conn, "tasks", task["id"], "is_send",
        task.get("is_send"), 1,
        reason=f"General Task Worker：退信恢复已确认可发 fallback {fallback.get('email')}",
        actor="task_worker",
    )
    if bounce and bounce.get("id") and bounce.get("fallback_contact_id") != fallback.get("id"):
        conn.execute(
            "UPDATE email_bounces SET fallback_contact_id=?,updated_at=? WHERE id=?",
            (fallback.get("id"), now, bounce["id"]),
        )
        SV.log_change(
            conn, "email_bounces", bounce["id"], "fallback_contact_id",
            bounce.get("fallback_contact_id"), fallback.get("id"),
            reason="P3.1 退信恢复确认替代邮箱",
            actor="task_worker",
        )
    TGS.resolve_gate(
        conn, task["id"],
        reason=f"verified email fallback ready: {fallback.get('email')}",
        actor="task_worker",
    )
    NS.resolve_notification(
        conn, f"task-worker-bounce-recovery:{task['id']}"
    )
    return {
        "executed": True,
        "action": "bounce_fallback_ready",
        "fallback_contact_id": fallback["id"],
        "fallback_email": fallback.get("email"),
    }


def _safe_research_bounce_recovery(
    conn, *, context: dict, worker_id: str, run_id: str,
) -> dict:
    task = context["task"]
    bounce = context.get("task_bounce") or context.get("latest_bounce")
    fallback, fallback_error = _verified_bounce_recovery_contact(conn, task)
    if fallback:
        return _activate_bounce_recovery_fallback(
            conn,
            task=task,
            bounce=bounce,
            fallback=fallback,
            worker_id=worker_id,
            run_id=run_id,
        )

    # P3.1 step 2: use only official-site general-email evidence already
    # stored in CRM. No website crawl/contact research is allowed here.
    selection = EBS.select_official_general_email_candidate(
        conn,
        str(task.get("customer_id") or ""),
        str((bounce or {}).get("recipient") or ""),
    )
    candidates = selection.get("candidate_ids") or []
    verification_attempts = []
    for contact_id in candidates:
        row = conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (contact_id, task["customer_id"]),
        ).fetchone()
        if not row:
            continue
        contact = dict(row)
        if str(contact.get("verify_result") or "") == "通过":
            continue
        check = EC.check(contact.get("email"), check_mx=True)
        old = dict(contact)
        verified_at = now_str()
        mx_value = (
            1 if check.get("mx_status") == "ok"
            else 0 if check.get("mx_status") == "none"
            else None
        )
        new_dnd = int(bool(contact.get("is_do_not_send")))
        if check.get("result") in {"无MX", "语法非法"}:
            new_dnd = 1
        elif (
            check.get("result") == "通过"
            and EBS.can_release_general_verification_dnd(contact)
        ):
            new_dnd = 0
        conn.execute(
            """UPDATE contacts SET
                 email_mx=?,verify_result=?,verify_note=?,verified_at=?,
                 is_do_not_send=?
               WHERE id=?""",
            (
                mx_value, check.get("result"), check.get("note"), verified_at,
                new_dnd, contact_id,
            ),
        )
        for field, new_value in (
            ("email_mx", mx_value),
            ("verify_result", check.get("result")),
            ("verify_note", check.get("note")),
            ("verified_at", verified_at),
            ("is_do_not_send", new_dnd),
        ):
            SV.log_change(
                conn, "contacts", contact_id, field, old.get(field), new_value,
                reason="P3.1 官网 general email 技术核验",
                actor="task_worker",
            )
        verification_attempts.append({
            "contact_id": contact_id,
            "result": check.get("result"),
            "mx_status": check.get("mx_status"),
        })
        refreshed, _ = _verified_bounce_recovery_contact(conn, task)
        if refreshed:
            activated = _activate_bounce_recovery_fallback(
                conn,
                task=task,
                bounce=bounce,
                fallback=refreshed,
                worker_id=worker_id,
                run_id=run_id,
            )
            activated["general_email_verification"] = verification_attempts
            activated["general_email_rule"] = EBS.GENERAL_EMAIL_RULE_VERSION
            return activated

    pending_ids = [
        cid for cid in candidates
        if (lambda r: r and str(r["verify_result"] or "") == "待核验")(
            conn.execute(
                "SELECT verify_result FROM contacts WHERE id=?",
                (cid,),
            ).fetchone()
        )
    ]
    if pending_ids:
        reason = (
            f"{selection.get('status') or 'official_general_email_pending'};"
            f" verification_attempts={verification_attempts}"
        )
        return _gate_bounce_recovery(
            conn,
            task=task,
            worker_id=worker_id,
            run_id=run_id,
            bounce=bounce,
            reason=reason,
            candidate_ids=pending_ids,
        )

    # P3.1 step 3: after general-email candidates are exhausted, use only
    # already-stored official procurement/sales mailbox evidence.
    business_selection = EBS.select_official_business_email_candidate(
        conn,
        str(task.get("customer_id") or ""),
        str((bounce or {}).get("recipient") or ""),
    )
    business_candidates = business_selection.get("candidate_ids") or []
    business_attempts = []
    for contact_id in business_candidates:
        row = conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (contact_id, task["customer_id"]),
        ).fetchone()
        if not row:
            continue
        contact = dict(row)
        if str(contact.get("verify_result") or "") == "通过":
            continue
        check = EC.check(contact.get("email"), check_mx=True)
        old = dict(contact)
        verified_at = now_str()
        mx_value = (
            1 if check.get("mx_status") == "ok"
            else 0 if check.get("mx_status") == "none"
            else None
        )
        new_dnd = int(bool(contact.get("is_do_not_send")))
        if check.get("result") in {"无MX", "语法非法"}:
            new_dnd = 1
        elif (
            check.get("result") == "通过"
            and EBS.can_release_general_verification_dnd(contact)
        ):
            new_dnd = 0
        conn.execute(
            """UPDATE contacts SET
                 email_mx=?,verify_result=?,verify_note=?,verified_at=?,
                 is_do_not_send=?
               WHERE id=?""",
            (
                mx_value, check.get("result"), check.get("note"), verified_at,
                new_dnd, contact_id,
            ),
        )
        for field, new_value in (
            ("email_mx", mx_value),
            ("verify_result", check.get("result")),
            ("verify_note", check.get("note")),
            ("verified_at", verified_at),
            ("is_do_not_send", new_dnd),
        ):
            SV.log_change(
                conn, "contacts", contact_id, field, old.get(field), new_value,
                reason="P3.1 官网 procurement/sales email 技术核验",
                actor="task_worker",
            )
        business_attempts.append({
            "contact_id": contact_id,
            "result": check.get("result"),
            "mx_status": check.get("mx_status"),
        })
        refreshed, _ = _verified_bounce_recovery_contact(conn, task)
        if refreshed:
            activated = _activate_bounce_recovery_fallback(
                conn,
                task=task,
                bounce=bounce,
                fallback=refreshed,
                worker_id=worker_id,
                run_id=run_id,
            )
            activated["business_email_verification"] = business_attempts
            activated["business_email_rule"] = EBS.BUSINESS_EMAIL_RULE_VERSION
            return activated

    business_pending_ids = [
        cid for cid in business_candidates
        if (lambda r: r and str(r["verify_result"] or "") == "待核验")(
            conn.execute(
                "SELECT verify_result FROM contacts WHERE id=?",
                (cid,),
            ).fetchone()
        )
    ]
    if business_pending_ids:
        reason = (
            f"{business_selection.get('status') or 'official_business_email_pending'};"
            f" general_verification_attempts={verification_attempts};"
            f" business_verification_attempts={business_attempts}"
        )
        return _gate_bounce_recovery(
            conn,
            task=task,
            worker_id=worker_id,
            run_id=run_id,
            bounce=bounce,
            reason=reason,
            candidate_ids=business_pending_ids,
        )

    # P3.1 step 4: consume accepted WhatsApp evidence only. Never call WA
    # lookup here and never treat a plain phone number as WhatsApp.
    wa_selection = EBS.select_accepted_whatsapp_candidate(
        conn,
        str(task.get("customer_id") or ""),
    )
    wa_contact = wa_selection.get("contact")
    if wa_contact:
        return _activate_bounce_recovery_whatsapp(
            conn,
            task=task,
            bounce=bounce,
            fallback=wa_contact,
            worker_id=worker_id,
            run_id=run_id,
            evidence=wa_selection.get("evidence"),
        )

    # P3.1 step 5: only an accepted promoted official website phone
    # with explicit country code may enter WA lookup. Queue at most one new
    # lookup per worker execution to avoid repeated extension prompts.
    lookup_candidates = PWL.bounce_lookup_candidates(
        conn,
        str(task.get("customer_id") or ""),
    )
    if lookup_candidates:
        candidate = lookup_candidates[0]
        try:
            lookup = PWL.queue_contact(
                conn,
                candidate["candidate_id"],
                candidate["prospect_contact_id"],
            )
        except Exception as exc:
            reason = (
                "official_phone_wa_lookup_transport_error;"
                f" contact_id={candidate['formal_contact_id']};"
                f" error={exc}"
            )
            return _gate_bounce_recovery(
                conn,
                task=task,
                worker_id=worker_id,
                run_id=run_id,
                bounce=bounce,
                reason=reason,
                candidate_ids=[candidate["formal_contact_id"]],
            )

        accepted_after_lookup = EBS.select_accepted_whatsapp_candidate(
            conn,
            str(task.get("customer_id") or ""),
        )
        accepted_contact = accepted_after_lookup.get("contact")
        if lookup.get("status") == "registered" and accepted_contact:
            activated = _activate_bounce_recovery_whatsapp(
                conn,
                task=task,
                bounce=bounce,
                fallback=accepted_contact,
                worker_id=worker_id,
                run_id=run_id,
                evidence=accepted_after_lookup.get("evidence"),
            )
            activated["phone_lookup"] = {
                "status": lookup.get("status"),
                "prospect_contact_id": candidate["prospect_contact_id"],
                "formal_contact_id": candidate["formal_contact_id"],
                "phone_e164": candidate["phone_e164"],
                "source_type": candidate.get("source_type"),
            }
            return activated

        reason = (
            f"official_phone_wa_lookup_{lookup.get('status') or 'unknown'};"
            f" prospect_contact_id={candidate['prospect_contact_id']};"
            f" formal_contact_id={candidate['formal_contact_id']};"
            f" phone={candidate['phone_e164']}"
        )
        return _gate_bounce_recovery(
            conn,
            task=task,
            worker_id=worker_id,
            run_id=run_id,
            bounce=bounce,
            reason=reason,
            candidate_ids=[candidate["formal_contact_id"]],
        )

    # P3.1 step 6: all reusable channels are exhausted. If a prior
    # final Gate has the exact same contact/channel evidence, do not crawl the
    # website again and do not create another notification occurrence.
    previous_gate = _bounce_gate_snapshot_from_note(task.get("note"))
    current_fingerprint = _bounce_recovery_evidence_fingerprint(
        conn, task, bounce
    )
    if (
        previous_gate
        and previous_gate.get("version") == BOUNCE_GATE_VERSION
        and previous_gate.get("stage") == "final_exhausted"
        and previous_gate.get("evidence_fingerprint") == current_fingerprint
    ):
        previous_research = (
            (previous_gate.get("layers") or {}).get("official_site_research")
            or {"status": "previously_completed"}
        )
        return _gate_bounce_recovery(
            conn,
            task=task,
            worker_id=worker_id,
            run_id=run_id,
            bounce=bounce,
            reason=str(previous_gate.get("reason") or "no_new_recovery_evidence"),
            candidate_ids=previous_gate.get("candidate_contact_ids") or [],
            stage="final_exhausted",
            research_summary=previous_research,
        )

    # Otherwise perform one official-site contact research pass. Persisted
    # contacts remain unverified + do-not-send and can never become a send
    # target in this step.
    # Keep the existing task claim, but release the writer before crawling.
    conn.commit()
    research = CRS.research_customer_contacts(
        conn,
        str(task.get("customer_id") or ""),
    )
    created_ids = [
        str(x.get("id"))
        for x in (research.get("created") or [])
        if x.get("id")
    ]
    existing_ids = [
        str(x.get("contact_id"))
        for x in (research.get("existing") or [])
        if x.get("contact_id")
    ]
    research_candidate_ids = created_ids + [
        cid for cid in existing_ids if cid not in created_ids
    ]
    reason = (
        "new_contact_research_completed;"
        f" status={research.get('status') or research.get('reason') or 'unknown'};"
        f" created={len(created_ids)};"
        f" existing={len(existing_ids)};"
        f" conflicts={int(research.get('conflict_count') or 0)};"
        f" skipped={len(research.get('skipped') or [])};"
        f" prior={wa_selection.get('status') or 'no_accepted_whatsapp'};"
        f" general_verification_attempts={verification_attempts};"
        f" business_verification_attempts={business_attempts}"
    )
    research_summary = {
        "status": research.get("status") or research.get("reason") or "unknown",
        "created_count": len(created_ids),
        "existing_count": len(existing_ids),
        "conflict_count": int(research.get("conflict_count") or 0),
        "skipped_count": len(research.get("skipped") or []),
    }
    return _gate_bounce_recovery(
        conn,
        task=task,
        worker_id=worker_id,
        run_id=run_id,
        bounce=bounce,
        reason=reason,
        candidate_ids=research_candidate_ids,
        stage="final_exhausted",
        research_summary=research_summary,
    )


def _execute_safe_write_plan(
    conn, *, context: dict, classification: dict, facts: dict, plan: dict,
    worker_id: str, run_id: str,
) -> dict:
    """Execute only the deterministic non-outbound P1 Safe Write allowlist."""
    task = context["task"]
    action = plan["action"]
    if action not in SAFE_WRITE_ACTIONS:
        return {
            "executed": False,
            "action": action,
            "reason": "not_in_safe_write_allowlist",
        }

    if action == "would_execute_opportunity_stage_workflow":
        return OES.execute(
            conn, task["id"], worker_id=worker_id, run_id=run_id,
        )

    # Defense in depth: even if a stale planner chose the generic
    # reply-close branch, an opportunity task must never be closed here.
    if (
        action == "would_close_wait_and_route_reply"
        and classification.get("inferred_task_type") == "opportunity_stage"
        and str(task.get("task_type") or "") in {
            "opportunity_research_company", "opportunity_qualify",
            "opportunity_nurture_review", "opportunity_explicit_action",
            "opportunity_research_dependency",
        }
    ):
        return {
            "executed": False,
            "action": action,
            "reason": "opportunity_task_cannot_be_closed_by_generic_reply",
        }

    if action == "would_prepare_linkedin_manual":
        return LOS.prepare_task(
            conn, task["id"], worker_id=worker_id, run_id=run_id,
        )

    if action == "would_close_superseded_first_touch":
        closed = _safe_mark_task_done(
            conn, task, worker_id=worker_id, run_id=run_id,
            reason="General Task Worker：旧首触达已被后续可靠实发取代",
        )
        return {"executed": closed, "action": "closed_superseded_first_touch"}

    if action == "would_close_or_pause":
        if not facts.get("should_pause"):
            return {
                "executed": False,
                "action": action,
                "reason": "pause_state_not_confirmed",
            }
        closed = _safe_mark_task_done(
            conn, task, worker_id=worker_id, run_id=run_id,
            reason="General Task Worker：客户/联系人已处于暂停、排除或 do-not-send，旧 Task 自动完成",
        )
        return {"executed": closed, "action": "closed_already_paused_task"}

    if action == "would_route_bounce_recovery":
        return _safe_route_bounce_recovery(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action == "would_research_bounce_recovery":
        return _safe_research_bounce_recovery(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action == "would_activate_bounce_fallback":
        return _safe_research_bounce_recovery(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action == "would_refresh_internal_review_contact":
        return _safe_refresh_internal_review_contact(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action == "would_re_score_internal_review_opportunity":
        return _safe_re_score_internal_review_opportunity(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action == "would_gate_internal_review_change":
        return _gate_internal_review_change(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
            reason=plan.get("reason") or "internal_review 检测到新变化",
        )

    if action == "would_internal_review":
        return _safe_internal_review(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action == "would_block_sent_state_uncertain":
        return _safe_gate_sent_state_uncertain(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action in {
        "would_pause_if_no_change",
        "would_pause_or_low_frequency",
        "would_review_then_pause_or_low_frequency",
        "would_roll_low_frequency_review",
    }:
        if (
            _explicit_low_frequency_requested(task)
            and not _explicit_pause_requested(task)
        ):
            return _safe_move_to_low_frequency(
                conn,
                context=context,
                facts=facts,
                worker_id=worker_id,
                run_id=run_id,
            )
        return _safe_pause_customer_and_close_task(
            conn,
            context=context,
            facts=facts,
            worker_id=worker_id,
            run_id=run_id,
        )

    if action in {"would_research_contact", "would_research_channel_or_contact"}:
        return _safe_research_contact(
            conn,
            context=context,
            worker_id=worker_id,
            run_id=run_id,
        )

    # would_close_wait_and_route_reply
    if classification.get("inferred_task_type") == "reply_review":
        return {
            "executed": False,
            "action": action,
            "reason": "reply_review_must_remain_open",
        }
    reply_event = context.get("latest_reply_event")
    if not reply_event or not reply_event.get("occurred_at_bj"):
        return {
            "executed": False,
            "action": action,
            "reason": "missing_canonical_reply_event",
        }
    reply_event_at = _dt(reply_event.get("occurred_at_bj"))
    sent_at = _dt(facts.get("last_sent_at"))
    if not reply_event_at or (sent_at and reply_event_at <= sent_at):
        return {
            "executed": False,
            "action": action,
            "reason": "canonical_reply_not_after_send_anchor",
        }
    if _has_active_dispatch_for_task(context, task["id"]):
        return {
            "executed": False,
            "action": action,
            "reason": "active_dispatch_requires_reconciliation",
        }
    closed = _safe_mark_task_done(
        conn, task, worker_id=worker_id, run_id=run_id,
        reason=f"General Task Worker：客户已真实回复 {reply_event['id']}，原等待/无回复条件失效",
    )
    if not closed:
        return {"executed": False, "action": action, "reason": "task_changed"}
    review = _ensure_reply_review_from_event(conn, context)
    resolved_notifications = NS.resolve_notifications_by_prefix(
        conn, f"reply-running-followup:{task['id']}:"
    )
    return {
        "executed": True,
        "action": "closed_wait_and_routed_reply",
        "reply_event_id": reply_event["id"],
        "reply_review": review,
        "resolved_notifications": resolved_notifications,
    }


def _shadow_items(selected: list[dict]) -> list[dict]:
    conn = get_conn()
    try:
        enriched = []
        for item in selected:
            context = load_task_context(conn, item["id"])
            classification = {
                "inferred_task_type": item["inferred_task_type"],
                "inference_source": item["inference_source"],
                "inference_confidence": item["inference_confidence"],
                "inference_rule_version": item["inference_rule_version"],
            }
            facts = evaluate_task_facts(context, classification)
            enriched.append({
                **item,
                "facts": facts,
                "context_refs": _context_refs(context),
                "commercial_assessment": context.get("commercial_assessment"),
                "planned_action": plan_task_action(context, classification, facts),
            })
        return enriched
    finally:
        conn.close()


DRAFT_PLAN_ACTIONS = {
    "would_prepare_followup_draft",
    "would_prepare_followup_whatsapp_draft",
    "would_prepare_referral_draft",
    "would_prepare_opportunity_followup_draft",
    "would_prepare_commercial_execution",
    "would_prepare_commercial_clarification",
    "would_prepare_first_touch_draft",
    "would_prepare_bounce_recovery_draft",
    "would_prepare_bounce_recovery_whatsapp_draft",
}
EXISTING_CUSTOMER_DRAFT_ACTIONS = DRAFT_PLAN_ACTIONS - {"would_prepare_first_touch_draft"}


def _draft_candidate_sort_key(item: dict) -> tuple:
    # Queue projections intentionally omit the full note body, so identify the
    # explicit cadence lane by its structured stage action as well as by note when
    # available.  Cadence work should not sit behind unrelated legacy backlog.
    action = str(item.get("action") or "")
    cadence = bool(
        _is_cadence_task(item)
        or re.match(r"^第(?:3-5|7-10|14-21)天跟进", action)
    )
    return (
        0 if cadence else 1,
        str(item.get("due_date") or "9999-12-31 23:59"),
        str(item.get("id") or ""),
    )


def _draft_candidates(due_items: list[dict], *, scope: str = "all") -> list[dict]:
    planned = _shadow_items(due_items)
    allowed = (
        EXISTING_CUSTOMER_DRAFT_ACTIONS
        if scope == "existing_customer"
        else DRAFT_PLAN_ACTIONS
    )
    candidates = [
        x for x in planned
        if (x.get("planned_action") or {}).get("action") in allowed
    ]
    candidates.sort(key=_draft_candidate_sort_key)
    return candidates


def _explicit_recovery_claim_allowed(item: dict) -> bool:
    """Only typed recovery lanes may reclaim a task already marked needs_human."""
    return str(item.get("inferred_task_type") or "") in {"bounce_recovery", "linkedin_manual"}


def _safe_write_items(selected: list[dict], *, run_id: str) -> list[dict]:
    import email_ai_provider as AIP
    import release_drain as DRAIN
    worker_id = f"general-task-worker:{os.getpid()}"
    results = []
    for item in selected:
        if DRAIN.holding("crm"):
            break
        conn = get_conn()
        claimed = False
        try:
            claimed = claim_task(
                conn, item["id"], worker_id=worker_id, run_id=run_id,
                allow_needs_human_recovery=_explicit_recovery_claim_allowed(item),
            )
            conn.commit()
            if not claimed:
                results.append({
                    **item,
                    "safe_write": {
                        "executed": False,
                        "action": "claim_skipped",
                        "reason": "task_not_claimable",
                    },
                })
                continue

            # Re-read after claim: decisions must be based on current facts, not
            # the earlier queue snapshot.
            context = load_task_context(conn, item["id"])
            classification = classify_task(context["task"])
            facts = evaluate_task_facts(context, classification)
            plan = plan_task_action(context, classification, facts)
            context_refs = _context_refs(context)
            parent_audit = SV.current_audit_context()
            with SV.audit_scope(
                run_id=run_id,
                evidence={
                    "parent_worker_run_id": parent_audit.get("worker_run_id"),
                    "task_id": item["id"],
                    "task_type": classification.get("inferred_task_type"),
                    "planned_action": plan.get("action"),
                    "context_refs": context_refs,
                },
            ):
                _persist_classification_audit(
                    conn, item["id"], classification, run_id=run_id
                )
                result = _execute_safe_write_plan(
                    conn,
                    context=context,
                    classification=classification,
                    facts=facts,
                    plan=plan,
                    worker_id=worker_id,
                    run_id=run_id,
                )
            if not result.get("executed"):
                release_task(
                    conn, item["id"], worker_id=worker_id, run_id=run_id,
                    state="deferred",
                )
            conn.commit()
            results.append({
                **item,
                **classification,
                "facts": facts,
                "context_refs": context_refs,
                "planned_action": plan,
                "safe_write": result,
            })
        except AIP.ProviderQuotaError:
            conn.rollback()
            if claimed:
                release_task(conn,item["id"],worker_id=worker_id,run_id=run_id,state=item.get("processing_state") or "idle")
                conn.commit()
            results.append({**item,"safe_write":{"executed":False,"action":"provider_quota_wait","approved":False,"scheduled":False,"sent":False}})
        except Exception as exc:
            conn.rollback()
            if claimed:
                try:
                    release_task(
                        conn, item["id"], worker_id=worker_id, run_id=run_id,
                        state="error",
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
            results.append({
                **item,
                "safe_write": {
                    "executed": False,
                    "action": "error",
                    "reason": str(exc),
                },
            })
        finally:
            conn.close()
    return results


def _generate_followup_draft(conn, task_id: str) -> dict:
    # Lazy import avoids coupling the always-on task scanner to Provider setup.
    import email_followup_service as EFS
    try:
        return EFS.generate_for_task(conn, task_id, create_draft=True)
    except EFS.EmailFollowupError as exc:
        # Identity/thread safety gates run BEFORE Provider inference. These
        # deterministic failures must NEVER consume the 30m/2h/24h AI
        # retry cadence. Escalate only a genuinely unverifiable mailbox to
        # a held human identity check, without creating/sending a draft.
        reason=str(exc)
        identity_gate=reason.split(":",1)[0] in {
            "personal_draft_foreign_thread_requires_handoff",
            "personal_draft_task_owner_mismatch",
            "personal_draft_preflight_blocked",
            "employee_followup_task_scope_mismatch",
        }
        shape_gate=("Provider did not return draft body" in reason or
                    "Provider did not return subject" in reason)
        # The generator commits its own persisted Provider failures; keep
        # that existing behavior for real transient generation errors.
        conn.commit()
        generation = conn.execute(
            """SELECT * FROM email_followup_generation
               WHERE task_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return {
            "status": "failed",
            "failure_kind": (
                "identity_thread_policy" if identity_gate else
                "provider_shape" if shape_gate else "provider_error"),
            "block_reason": reason,
            "outbox_id": None,
            "created_draft": False,
            "channel": "email",
            "generation_id": generation["id"] if generation else None,
            "requires_human": identity_gate or shape_gate,
            "provider_failure_persisted": not identity_gate,
        }


def _generate_followup_whatsapp_draft(conn, task_id: str) -> dict:
    """Generate a normal cadence WhatsApp follow-up into awaiting_approval only."""
    import agent_work_service as AWS
    import email_ai_provider as AIP
    import email_ai_service as EAIS
    import email_followup_service as EFS
    import luoke_business_context as LBC

    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        return {
            "status": "blocked", "block_reason": "task_not_found",
            "channel": "whatsapp", "outbox_id": None, "created_draft": False,
        }
    task = dict(task_row)
    policy = _structured_policy(task) or {}
    import cadence_policy_owner_service as CADENCE_OWNER
    if CADENCE_OWNER.is_machine_cadence(task) and not CADENCE_OWNER.can_generate(
        conn, task["customer_id"], task["task_type"]
    ):
        return {"status":"blocked","block_reason":"cadence_policy_owner_conflict",
                "channel":"whatsapp","outbox_id":None,"created_draft":False}

    if str(policy.get("channel") or "").lower() != "whatsapp" or not bool(task.get("is_send")):
        return {
            "status": "blocked", "block_reason": "followup_not_whatsapp_ready",
            "channel": "whatsapp", "outbox_id": None, "created_draft": False,
        }

    context = load_task_context(conn, task_id)
    latest_wa = context.get("latest_sent_whatsapp") or {}
    latest_contact_id = str(latest_wa.get("contact_id") or "").strip()
    contact = next(
        (
            dict(item) for item in (context.get("contacts") or [])
            if str(item.get("id") or "").strip() == latest_contact_id
        ),
        None,
    )
    if not contact:
        latest_phone = re.sub(r"\D", "", str(latest_wa.get("phone_e164") or ""))
        contact = next(
            (
                dict(item) for item in (context.get("contacts") or [])
                if latest_phone
                and re.sub(r"\D", "", str(item.get("whatsapp") or "")) == latest_phone
            ),
            None,
        )
    if not contact:
        return {
            "status": "blocked", "block_reason": "no_whatsapp_contact_for_followup",
            "channel": "whatsapp", "outbox_id": None, "created_draft": False,
        }
    if bool(contact.get("is_do_not_send")) or not str(contact.get("whatsapp") or "").strip():
        return {
            "status": "blocked", "block_reason": "whatsapp_contact_not_sendable",
            "channel": "whatsapp", "outbox_id": None, "created_draft": False,
        }

    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (task["customer_id"],)
    ).fetchone()
    if not customer_row:
        return {
            "status": "blocked", "block_reason": "customer_not_found",
            "channel": "whatsapp", "outbox_id": None, "created_draft": False,
        }
    customer = dict(customer_row)

    history = EAIS._recent_history(conn, task["customer_id"], None)
    allowed = EAIS._allowed_products(conn)
    focus = EFS._focus_products(conn, task, history, allowed)
    memory = EFS._followup_memory(conn, task, history=history, focus_products=focus)
    latest_event = context.get("latest_outbound_event") or {}
    business_context = LBC.provider_context(conn, technical=bool(focus))
    provider_context = {
        "task": {
            "id": task["id"],
            "action": task.get("action"),
            "due_date": task.get("due_date"),
            "priority": task.get("priority"),
            "note": str(task.get("note") or "")[:5000],
            "task_type": task.get("task_type"),
        },
        "customer": {
            "id": customer["id"],
            "name": customer.get("name"),
            "country": customer.get("country"),
            "customer_type": customer.get("customer_type"),
            "status": customer.get("status"),
            "profile_excerpt": str(customer.get("profile_md") or "")[:5000],
        },
        "contact": {
            "id": contact["id"],
            "name": contact.get("name"),
            "role": contact.get("role"),
            "role_class": contact.get("role_class"),
            "whatsapp": contact.get("whatsapp"),
        },
        "latest_outbound": {
            "subject": latest_event.get("subject"),
            "body": latest_event.get("body"),
            "occurred_at_bj": latest_event.get("occurred_at_bj"),
            "channel": latest_event.get("channel"),
        },
        "recent_history": history,
        "followup_memory": memory,
        "focus_products": focus,
        "luoke_business_context": business_context,
        "allowed_products": [{
            "code": p.get("code"),
            "name": p.get("name"),
            "cas": p.get("cas"),
            "category": p.get("category"),
            "applications": p.get("applications"),
            "aliases": EAIS._aliases(p.get("aliases")),
            "source": p.get("source"),
        } for p in allowed],
        "constraints": {
            "channel": "whatsapp",
            "rules": [
                "Generate one concise professional English WhatsApp follow-up only.",
                "Continue the same WhatsApp conversation after a real earlier outbound message.",
                "Do not write an email subject or email signature.",
                "Do not repeat the previous full product list.",
                "Use followup_memory/recent_history and do not invent customer facts, prices, specifications, stock, lead time or test results.",
                "If the contact is sales/marketing/general contact, use low-friction referral wording.",
                f"{LBC.COMPANY['short_name']} sources and supplies polymer additives from China; never claim an owned factory or advertise 'trading company' in customer copy.",
                "Sender identity is Alex Li.",
                "Human approval is mandatory before any send.",
            ],
        },
    }

    if conn.in_transaction:
        conn.commit()
    try:
        raw = AIP.generate_followup(provider_context)
    except AIP.ProviderQuotaError:
        raise
    except AIP.EmailAIError as exc:
        NS.upsert_notification(
            conn,
            dedupe_key=f"cadence-wa-ai:{task_id}",
            kind="agent_ai_failure",
            severity="error",
            title="AI WhatsApp 跟进生成失败",
            body=(
                f"客户：{customer.get('name') or customer['id']}；待办：{task_id}；"
                f"{exc}。系统未创建发送草稿。"
            ),
            customer_id=task["customer_id"],
        )
        conn.commit()
        return {
            "status": "failed", "failure_kind": "provider_error",
            "block_reason": str(exc), "channel": "whatsapp",
            "outbox_id": None, "created_draft": False,
            "provider_failure_persisted": True,
        }

    message = LBC.strip_email_signature(
        str(raw.get("suggested_body") or raw.get("suggested_message") or "")
    ).strip()
    risks = [str(x).strip() for x in (raw.get("risk_flags") or []) if str(x).strip()]
    if not message:
        risks.append("missing_followup_body")
    policy_catalog = (
        (business_context.get("product_policy") or {}).get("sellable_product_catalog") or []
    )
    focus_codes = {str(code or "").strip().upper() for code in focus if str(code or "").strip()}
    focus_rows = [
        product for product in allowed
        if str(product.get("code") or "").strip().upper() in focus_codes
    ]
    risks.extend(LBC.validate_customer_facing_text(
        message,
        task_allowed_products=focus_rows,
        sellable_products=policy_catalog,
    ))
    risks = list(dict.fromkeys(risks))
    if risks:
        return {
            "status": "needs_review", "failure_kind": "safety_block",
            "block_reason": "；".join(risks), "channel": "whatsapp",
            "outbox_id": None, "created_draft": False, "requires_human": True,
        }

    raw_context = json.dumps(
        {"prompt_version": AIP.FOLLOWUP_PROMPT_VERSION, "context": provider_context},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    created = AWS._create_wa_draft(
        conn,
        customer,
        contact,
        task_id,
        f"cadence:{task_id}",
        "followup",
        {
            "message": message,
            "provider": AIP.provider_status(),
            "prompt_version": AIP.FOLLOWUP_PROMPT_VERSION,
            "context_hash": hashlib.sha256(raw_context).hexdigest(),
            "metadata": {
                "summary": str(raw.get("summary") or "").strip(),
                "confidence": raw.get("confidence"),
                "risk_flags": risks,
                "focus_products": focus,
                "source": "customer-cadence-followup",
            },
            "audit_reason": (
                "客户节奏任务沿用最近真实 WhatsApp 渠道生成待审批跟进草稿；"
                "未批准、未排程、未发送"
            ),
        },
        actor="task_worker",
    )
    if created.get("blocked"):
        return {
            "status": "blocked",
            "block_reason": created.get("blocked"),
            "channel": "whatsapp",
            "outbox_id": created.get("outbox_id"),
            "created_draft": False,
            "approval_budget": created.get("approval_budget"),
        }
    NS.resolve_notification(conn, f"cadence-wa-ai:{task_id}")
    return {
        "status": "generated",
        "channel": "whatsapp",
        "outbox_id": created.get("outbox_id"),
        "created_draft": bool(created.get("created")),
        "candidate_id": f"cadence:{task_id}",
        "fallback_contact_id": contact["id"],
    }


def _generate_referral_whatsapp_draft(conn, task_id: str, referral: dict) -> dict:
    import agent_work_service as AWS
    import email_ai_provider as AIP
    import initial_outreach_ai as IOAI
    import luoke_business_context as LBC

    contact_id = str(referral.get("contact_id") or "").strip()
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    contact_row = conn.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (referral.get("customer_id"),)
    ).fetchone()
    if not task_row or not contact_row or not customer_row:
        return {
            "status": "blocked", "block_reason": "referral_whatsapp_context_missing",
            "outbox_id": None, "created_draft": False, "channel": "whatsapp",
        }
    task = dict(task_row)
    contact = dict(contact_row)
    customer = dict(customer_row)
    if contact.get("is_do_not_send"):
        return {
            "status": "blocked", "block_reason": "referral_contact_do_not_send",
            "outbox_id": None, "created_draft": False, "channel": "whatsapp",
        }
    phone = re.sub(r"\D", "", str(contact.get("whatsapp") or ""))
    expected = re.sub(r"\D", "", str(referral.get("referred_phone") or ""))
    try:
        evidence = json.loads(referral.get("evidence_json") or "{}")
    except Exception:
        evidence = {}
    if not phone or not expected or phone != expected or str(evidence.get("wa_lookup_status") or "") != "registered":
        return {
            "status": "blocked", "block_reason": "referral_whatsapp_not_verified",
            "outbox_id": None, "created_draft": False, "channel": "whatsapp",
        }
    existing = AWS._active_task_outbox(conn, task_id)
    if existing:
        return existing

    source_event = {}
    source_event_id = str(referral.get("source_event_id") or "").strip()
    if source_event_id:
        row = conn.execute(
            """SELECT id,channel,direction,event_type,occurred_at_bj,subject,summary,body,outcome
               FROM events WHERE id=? AND customer_id=?""",
            (source_event_id, customer["id"]),
        ).fetchone()
        if row:
            source_event = dict(row)
            source_event["body"] = str(source_event.get("body") or "")[:3000]
            source_event["summary"] = str(source_event.get("summary") or "")[:1200]
    gateway_mode = str(contact.get("role_class") or "") not in {"procurement", "technical"}
    context = {
        "prospect": {
            "candidate_id": f"referral:{referral.get('id')}",
            "company_name": customer.get("name"),
            "country": customer.get("country"),
            "website": customer.get("website"),
            "domain": customer.get("domain"),
            "company_type": customer.get("customer_type") or customer.get("type"),
            "description": str(customer.get("profile_md") or "")[:800],
            "buyer_fit": "existing_customer_referral",
            "buyer_fit_reason": "Existing customer explicitly referred this contact.",
            "country_validation_status": "existing_crm_customer",
        },
        "contact": {
            "contact_id": contact.get("id"),
            "name": contact.get("name"),
            "job_title": contact.get("role"),
            "role_type": contact.get("role_class"),
            "whatsapp": contact.get("whatsapp"),
        },
        "strategy": {
            "channel": "whatsapp",
            "gateway_mode": gateway_mode,
            "objective": (
                "Briefly mention the verified customer referral and ask to be routed to purchasing/technical evaluation."
                if gateway_mode else
                "Briefly mention the verified customer referral and start a low-friction sourcing conversation with this contact."
            ),
        },
        "product_matches": [],
        "allowed_products": [],
        "evidence": [{
            "evidence_type": "customer_referral",
            "source_title": "Matched customer WhatsApp referral",
            "source_url": "",
            "text": str((evidence or {}).get("text_excerpt") or source_event.get("body") or "")[:3000],
            "confidence": float(referral.get("confidence") or 0.95),
            "provenance": "crm_referral_detection",
        }],
        "referral_context": {
            "source_event": source_event,
            "referred_name": referral.get("referred_name"),
            "referred_role": referral.get("referred_role"),
            "referred_phone": referral.get("referred_phone"),
            "wa_registration": "confirmed",
        },
        "luoke_business_context": LBC.provider_context(conn, technical=False),
        "constraints": [
            "This is the first message to a newly referred contact, not a reply thread.",
            "The matched customer referral is the only authority for saying the contact was referred.",
            "Do not invent who referred whom, purchasing authority, prior familiarity, customer needs, prices, or product use.",
            "Do not introduce exact product grades because no grade is authorized by the referral evidence.",
            "If the contact role is uncertain, ask whether they handle raw-material purchasing/technical evaluation or can route Alex to the correct colleague.",
            "Keep WhatsApp concise and professional; do not mention internal CRM/verification mechanics.",
            f"{LBC.COMPANY['short_name']} sources and supplies polymer additives from China; never claim an owned factory or advertise 'trading company' in customer copy.",
        ],
    }
    provider = AIP.provider_status()
    if not provider.get("configured"):
        return {
            "status": "failed", "failure_kind": "provider_error",
            "block_reason": "AI Provider 未配置", "outbox_id": None,
            "created_draft": False, "channel": "whatsapp",
        }
    if conn.in_transaction:
        conn.commit()
    try:
        raw = AIP.generate_initial_outreach(context)
    except AIP.ProviderQuotaError:
        raise
    except Exception as exc:
        return {
            "status": "failed", "failure_kind": "provider_error",
            "block_reason": str(exc), "outbox_id": None,
            "created_draft": False, "channel": "whatsapp",
            "provider_failure_persisted": False,
        }
    message = IOAI._strip_signature(str(raw.get("suggested_message") or ""))
    risks = [str(x).strip() for x in raw.get("risk_flags") or [] if str(x).strip()]
    risks.extend(LBC.validate_customer_facing_text(
        message,
        task_allowed_products=[],
        sellable_products=((context.get("luoke_business_context") or {}).get("product_policy") or {}).get("sellable_product_catalog") or [],
    ))
    if not message:
        risks.append("AI 未生成 WhatsApp message")
    if IOAI._manufacturer_claim(message):
        risks.append("AI 文案错误暗示洛可是生产厂家")
    confidence = float(raw.get("confidence") or 0)
    if confidence < IOAI.MIN_CONFIDENCE:
        risks.append(f"AI 首轮开发置信度过低：{confidence:.2f}")
    if gateway_mode and not any(x in message.lower() for x in ("connect", "colleague", "responsible", "purchasing", "procurement", "technical")):
        risks.append("转介联系人职责不明，但文案未请求职责确认/正确同事转介")
    if risks:
        return {
            "status": "blocked", "failure_kind": "safety_block",
            "block_reason": "AI 转介 WhatsApp 文案安全检查未通过：" + "；".join(dict.fromkeys(risks)),
            "outbox_id": None, "created_draft": False, "channel": "whatsapp",
        }
    context_hash = hashlib.sha256(
        json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    ai_draft = {
        "message": message,
        "provider": provider,
        "context_hash": context_hash,
        "metadata": {
            "summary": raw.get("summary"),
            "draft_strategy": raw.get("draft_strategy"),
            "personalization_basis": raw.get("personalization_basis") or [],
            "focus_products": [],
            "confidence": confidence,
            "risk_flags": [],
            "referral_detection_id": referral.get("id"),
            "provider_payload": raw,
        },
    }
    created = AWS._create_wa_draft(
        conn, customer, contact, task_id, f"referral:{referral.get('id')}",
        "referral", ai_draft, actor="general_task_worker",
    )
    result = {
        "status": "generated" if created.get("outbox_id") else ("blocked" if created.get("blocked") else "no_draft"),
        "outbox_id": created.get("outbox_id"),
        "created_draft": bool(created.get("outbox_id")),
        "channel": "whatsapp",
        "referral_detection_id": referral.get("id"),
        "referral_contact_id": contact_id,
        **created,
    }
    if result.get("outbox_id"):
        evidence["whatsapp_outbox_id"] = result["outbox_id"]
        conn.execute(
            """UPDATE referral_detection SET status='auto_applied_draft',evidence_json=?,
               note=?,updated_at=? WHERE id=?""",
            (json.dumps(evidence, ensure_ascii=False),
             "转介绍联系人已由真实 AI Provider 生成 WhatsApp awaiting_approval 草稿；未批准、未排程、未发送。",
             now_str(), referral["id"]),
        )
    return result


def _generate_referral_draft(conn, task_id: str) -> dict:
    """Generate a fresh first-contact draft for the exact referred contact."""
    import email_followup_service as EFS
    detection = conn.execute(
        """SELECT * FROM referral_detection
           WHERE task_id=? AND contact_id IS NOT NULL
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if not detection:
        return {
            "status": "blocked", "block_reason": "referral_detection_missing",
            "outbox_id": None, "created_draft": False, "channel": "email",
            "requires_human": True,
        }
    referral = dict(detection)
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    policy = _structured_policy(dict(task_row)) if task_row else {}
    channel = str((policy or {}).get("channel") or "email").strip().lower()
    if channel == "whatsapp":
        return _generate_referral_whatsapp_draft(conn, task_id, referral)
    contact_id = str(referral.get("contact_id") or "").strip()
    if not contact_id:
        return {
            "status": "blocked", "block_reason": "referral_contact_missing",
            "outbox_id": None, "created_draft": False, "channel": "email",
            "requires_human": True,
        }
    try:
        result = EFS.generate_for_task(
            conn, task_id, create_draft=True, preferred_contact_id=contact_id
        )
    except EFS.EmailFollowupError as exc:
        conn.commit()
        generation = conn.execute(
            """SELECT * FROM email_followup_generation
               WHERE task_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return {
            "status": "failed", "failure_kind": "provider_error",
            "block_reason": str(exc), "outbox_id": None,
            "created_draft": False, "channel": "email",
            "referral_detection_id": referral.get("id"),
            "referral_contact_id": contact_id,
            "generation_id": generation["id"] if generation else None,
            "provider_failure_persisted": True,
        }
    result["channel"] = "email"
    result["referral_detection_id"] = referral.get("id")
    result["referral_contact_id"] = contact_id
    if result.get("outbox_id"):
        conn.execute(
            """UPDATE referral_detection
               SET status='auto_applied_draft',email_outbox_id=?,
                   note=?,updated_at=? WHERE id=?""",
            (
                result["outbox_id"],
                "转介绍联系人已由真实 AI Provider 生成 awaiting_approval 草稿；未批准、未排程、未发送。",
                now_str(), referral["id"],
            ),
        )
    return result


def _generate_opportunity_followup_draft(conn, task_id: str) -> dict:
    import opportunity_draft_service as ODS
    return ODS.generate_for_task(conn, task_id)


def _generate_bounce_recovery_draft(conn, task_id: str) -> dict:
    import email_followup_service as EFS
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        return {"blocked": "task_not_found"}
    task = dict(task_row)
    fallback, fallback_error = _verified_bounce_recovery_contact(conn, task)
    if not fallback:
        return {"blocked": fallback_error or "no_verified_sendable_fallback"}
    try:
        result = EFS.generate_for_task(
            conn,
            task_id,
            create_draft=True,
            preferred_contact_id=fallback["id"],
        )
    except EFS.EmailFollowupError as exc:
        conn.commit()
        generation = conn.execute(
            """SELECT * FROM email_followup_generation
               WHERE task_id=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        return {
            "status": "failed",
            "failure_kind": "provider_error",
            "block_reason": str(exc),
            "outbox_id": None,
            "created_draft": False,
            "channel": "email",
            "fallback_contact_id": fallback["id"],
            "generation_id": generation["id"] if generation else None,
            "provider_failure_persisted": True,
        }
    result["channel"] = "email"
    result["fallback_contact_id"] = fallback["id"]
    return result


def _generate_bounce_recovery_whatsapp_draft(conn, task_id: str) -> dict:
    import agent_work_service as AWS
    import email_ai_provider as AIP
    import email_ai_service as EAIS
    import luoke_business_context as LBC
    import whatsapp_outbox_service as WOS

    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        return {"blocked": "task_not_found"}
    task = dict(task_row)
    policy = _structured_policy(task) or {}
    if (
        str(task.get("auto_policy") or "") != "prepare_whatsapp"
        or str(policy.get("channel") or "") != "whatsapp"
        or not bool(task.get("is_send"))
    ):
        return {"blocked": "bounce_recovery_not_whatsapp_ready"}

    active_wa = conn.execute(
        """SELECT * FROM whatsapp_outbox
           WHERE task_id=? AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    active_email = conn.execute(
        """SELECT id,status FROM email_outbox
           WHERE task_id=? AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if active_email:
        return {"blocked": "active_email_outbox_exists_for_whatsapp_recovery"}
    if active_wa:
        return {
            "status": "generated",
            "channel": "whatsapp",
            "outbox_id": active_wa["id"],
            "created_draft": False,
            "fallback_contact_id": active_wa["contact_id"],
        }

    approval_budget = ABS.check(conn, "whatsapp",customer_id=task["customer_id"])
    if not approval_budget["allowed"]:
        return {
            "status": "approval_cap_reached",
            "block_reason": "approval_cap_reached",
            "channel": "whatsapp",
            "outbox_id": None,
            "created_draft": False,
            "approval_budget": approval_budget,
        }

    bounce = _task_bounce(conn, task)
    if not bounce:
        return {"blocked": "missing_bounce_record"}
    fallback_id = str(bounce.get("fallback_contact_id") or "").strip()
    if not fallback_id:
        return {"blocked": "missing_bounce_fallback_contact"}
    contact_row = conn.execute(
        "SELECT * FROM contacts WHERE id=? AND customer_id=?",
        (fallback_id, task["customer_id"]),
    ).fetchone()
    if not contact_row:
        return {"blocked": "bounce_fallback_contact_missing"}
    contact = dict(contact_row)
    if bool(contact.get("is_do_not_send")):
        return {"blocked": "bounce_fallback_contact_do_not_send"}
    if not str(contact.get("whatsapp") or "").strip():
        return {"blocked": "bounce_fallback_missing_whatsapp"}
    evidence = EBS._accepted_whatsapp_evidence(
        conn,
        customer_id=str(task.get("customer_id") or ""),
        contact=contact,
    )
    if not evidence:
        return {"blocked": "bounce_fallback_whatsapp_not_accepted"}

    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?",
        (task["customer_id"],),
    ).fetchone()
    if not customer_row:
        return {"blocked": "customer_not_found"}
    customer = dict(customer_row)
    lifecycle = CLS.automatic_outreach_guard(conn, customer["id"])
    if not lifecycle["allowed"]:
        return {
            "blocked": lifecycle["blocked"],
            "lifecycle": lifecycle,
        }

    timing = AWS._safe_send_time(customer, "whatsapp")
    if not timing.get("send_at_beijing"):
        return {"blocked": timing.get("note") or "missing_safe_send_time"}

    allowed_products: list[dict] = []
    business_context = LBC.provider_context(conn, technical=False)
    context = {
        "task": {
            "id": task["id"],
            "action": task.get("action"),
            "note": str(task.get("note") or "")[:5000],
            "task_type": task.get("task_type"),
        },
        "customer": {
            "id": customer["id"],
            "name": customer.get("name"),
            "country": customer.get("country"),
            "customer_type": customer.get("customer_type"),
            "status": customer.get("status"),
            "profile_excerpt": str(customer.get("profile_md") or "")[:5000],
        },
        "contact": {
            "id": contact["id"],
            "name": contact.get("name"),
            "role": contact.get("role"),
            "role_class": contact.get("role_class"),
            "whatsapp": contact.get("whatsapp"),
        },
        "bounce": {
            "recipient": bounce.get("recipient"),
            "status_code": bounce.get("status_code"),
            "diagnostic": str(bounce.get("diagnostic") or "")[:1000],
        },
        "accepted_whatsapp_evidence": evidence,
        "recent_history": EAIS._recent_history(conn, task["customer_id"], None),
        "luoke_business_context": business_context,
        "allowed_products": allowed_products,
        "constraints": {
            "channel": "whatsapp",
            "rules": [
                "Generate exactly one concise professional English WhatsApp outreach message.",
                "This is a fresh bounce-recovery contact, not a reply.",
                "Do not imply this recipient saw the bounced email.",
                "Ask for referral to purchasing/sourcing/technical evaluation or confirm whether this recipient handles that area.",
                "Do not quote prices, promise samples, or list specific product grades.",
                f"{LBC.COMPANY['short_name']} sources and supplies polymer additives from China; never claim an owned factory or advertise 'trading company' in customer copy.",
                "Sender identity is Alex Li.",
                "Human approval is mandatory before any send.",
            ],
        },
    }
    raw_context = json.dumps(
        {
            "prompt_version": AIP.BOUNCE_RECOVERY_WHATSAPP_PROMPT_VERSION,
            "context": context,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    context_hash = hashlib.sha256(raw_context).hexdigest()

    provider = AIP.provider_status()
    if not provider.get("configured"):
        reason = "AI Provider 未配置，不能生成退信恢复 WhatsApp 草稿"
        NS.upsert_notification(
            conn,
            dedupe_key=f"bounce-recovery-wa-ai:{task_id}",
            kind="agent_ai_failure",
            severity="error",
            title="AI WhatsApp 退信恢复生成失败",
            body=f"客户：{customer.get('name') or customer['id']}；待办：{task_id}；{reason}。系统未创建发送草稿。",
            customer_id=task["customer_id"],
        )
        conn.commit()
        return {
            "status": "failed",
            "failure_kind": "provider_error",
            "block_reason": reason,
            "channel": "whatsapp",
            "outbox_id": None,
            "created_draft": False,
            "fallback_contact_id": contact["id"],
            "provider_failure_persisted": True,
        }

    if conn.in_transaction:
        conn.commit()
    try:
        raw = AIP.generate_bounce_recovery_whatsapp(context)
    except AIP.ProviderQuotaError:
        raise
    except AIP.EmailAIError as exc:
        NS.upsert_notification(
            conn,
            dedupe_key=f"bounce-recovery-wa-ai:{task_id}",
            kind="agent_ai_failure",
            severity="error",
            title="AI WhatsApp 退信恢复生成失败",
            body=(
                f"客户：{customer.get('name') or customer['id']}；"
                f"待办：{task_id}；Provider：{AIP.current_mode()}；{exc}。"
                "系统未创建新的 WhatsApp 发送草稿。"
            ),
            customer_id=task["customer_id"],
        )
        conn.commit()
        return {
            "status": "failed",
            "failure_kind": "provider_error",
            "block_reason": str(exc),
            "channel": "whatsapp",
            "outbox_id": None,
            "created_draft": False,
            "fallback_contact_id": contact["id"],
            "provider_failure_persisted": True,
        }

    risks = [
        str(x).strip() for x in (raw.get("risk_flags") or []) if str(x).strip()
    ]
    message = str(raw.get("suggested_message") or "").strip()[:4096]
    if not message:
        risks.append("missing_suggested_message")
    policy_catalog = (
        (business_context.get("product_policy") or {})
        .get("sellable_product_catalog") or []
    )
    risks.extend(
        LBC.validate_customer_facing_text(
            message,
            task_allowed_products=[],
            sellable_products=policy_catalog,
        )
    )
    risks = list(dict.fromkeys(risks))
    if risks:
        reason = "AI WhatsApp 退信恢复文案需要人工复核：" + "；".join(risks)
        NS.upsert_notification(
            conn,
            dedupe_key=f"bounce-recovery-wa-ai:{task_id}",
            kind="agent_ai_failure",
            severity="warning",
            title="AI WhatsApp 退信恢复文案被安全门禁阻止",
            body=(
                f"客户：{customer.get('name') or customer['id']}；"
                f"待办：{task_id}；{reason}。系统未创建发送草稿。"
            ),
            customer_id=task["customer_id"],
        )
        conn.commit()
        return {
            "status": "needs_review",
            "failure_kind": "safety_block",
            "block_reason": reason,
            "channel": "whatsapp",
            "outbox_id": None,
            "created_draft": False,
            "fallback_contact_id": contact["id"],
            "requires_human": True,
        }

    payload = WOS.validate_payload({
        "recipient_name": contact.get("name") or customer.get("name") or contact["id"],
        "phone_e164": contact.get("whatsapp"),
        "message": message,
        "send_at_beijing": timing["send_at_beijing"],
        "mode": "auto_send",
    })
    try:
        ABS.require_slot(conn, "whatsapp",customer_id=task["customer_id"])
    except ABS.ApprovalBudgetExceeded as exc:
        return {
            "status": "approval_cap_reached",
            "block_reason": "approval_cap_reached",
            "channel": "whatsapp",
            "outbox_id": None,
            "created_draft": False,
            "approval_budget": exc.result,
        }
    wid = IdGen(conn, "whatsapp_outbox", "WAO").next()
    now = now_str()
    metadata = {
        "summary": str(raw.get("summary") or "").strip(),
        "suggested_next_step": str(raw.get("suggested_next_step") or "").strip(),
        "confidence": raw.get("confidence"),
        "risk_flags": risks,
        "accepted_whatsapp_evidence": evidence,
        "bounce_recipient": bounce.get("recipient"),
    }
    import approval_draft_persistence as DRAFT_DB
    DRAFT_DB.insert_sqlite(conn,DRAFT_DB.WHATSAPP,
        (
            wid, customer["id"], contact["id"], task_id,
            payload["recipient_name"], payload["phone_e164"], payload["message"],
            payload["send_at_beijing"], payload["mode"], "awaiting_approval","awaiting_approval",payload["content_hash"],
            now, now, provider.get("mode"),
            provider.get("effective_model") or provider.get("model"),
            AIP.BOUNCE_RECOVERY_WHATSAPP_PROMPT_VERSION,
            context_hash, json.dumps(metadata, ensure_ascii=False),
        ),
    )
    SV.log_change(
        conn, "whatsapp_outbox", wid, "created", None, "awaiting_approval",
        reason=(
            "General Task Worker 使用真实 AI Provider 生成退信恢复 WhatsApp 草稿；"
            "仅待审批，未批准、未排程、未发送"
        ),
        actor="task_worker",
    )
    NS.resolve_notification(conn, f"bounce-recovery-wa-ai:{task_id}")
    return {
        "status": "generated",
        "channel": "whatsapp",
        "outbox_id": wid,
        "created_draft": True,
        "fallback_contact_id": contact["id"],
        "ai_provider": provider.get("mode"),
        "ai_model": provider.get("effective_model") or provider.get("model"),
        "ai_prompt_version": AIP.BOUNCE_RECOVERY_WHATSAPP_PROMPT_VERSION,
    }


def _generate_opportunity_commercial_draft(conn, task_id: str, *, clarification: bool = False) -> dict:
    import opportunity_commercial_draft_service as OCDS
    return OCDS.generate_for_task(conn, task_id, clarification=clarification)

def _generate_reply_routed_draft(conn, task_id: str) -> dict:
    import reply_draft_adapter_service as RDAS
    return RDAS.generate_for_task(conn, task_id)


def _generate_first_touch_draft(conn, task_id: str) -> dict:
    import agent_work_service as AWS
    return AWS.prepare_existing_first_touch_draft(conn, task_id)


def _activate_due_followup_for_draft(
    conn, *, task: dict, worker_id: str, run_id: str,
) -> dict:
    """Promote a fact-gated legacy wait into an approval-gated Email follow-up Task.

    This never creates an outbox and never approves/schedules/sends.  It only makes
    explicit the send semantics that EmailFollowupService independently requires.
    Caller must already have planned ``would_prepare_followup_draft`` with
    ``may_prepare_draft=True``.
    """
    if (
        task.get("kind") in {"action", "follow_up"}
        and bool(task.get("is_send"))
        and str(task.get("task_type") or "").strip() == "no_reply_followup"
        and (_structured_policy(task) or {}).get("channel") == "email"
    ):
        return task

    before = dict(task)
    now = now_str()
    policy = {
        "on_reply": "analyze_reply",
        "on_no_reply": "prepare_followup",
        "on_bounce": "disable_bounced_contact",
        "after_max_attempts": "low_frequency",
        "channel": "email",
        "allow_channel_switch": False,
        "requires_approval": True,
    }
    note = str(task.get("note") or "").rstrip()
    activation_line = (
        f"【General Task Worker 跟进激活】{now}：已核验真实发送、无回复/退信/重复草稿；"
        "将旧 waiting/no-reply 节点显式转为 Email follow_up，仅允许生成 awaiting_approval；"
        "禁止自动批准、排程或发送。"
    )
    if activation_line not in note:
        note = (note + "\n\n" + activation_line).strip()
    cur = conn.execute(
        """UPDATE tasks SET
             kind='follow_up',is_send=1,task_type='no_reply_followup',
             rule_version=?,requires_approval=1,auto_policy='prepare_followup',policy_json=?,
             note=?,worker_state='pending',updated_at=?
           WHERE id=? AND status='open' AND claimed_by=?""",
        (
            TRP.TASK_RULE_VERSION,
            TRP.policy_to_json(policy, default_requires_approval=True),
            note, now, task["id"], worker_id,
        ),
    )
    if cur.rowcount != 1:
        raise RuntimeError("followup_activation_task_changed")
    after_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
    after = dict(after_row) if after_row else {}
    SV.log_changes(
        conn, "tasks", task["id"], before, after,
        reason=(
            "General Task Worker：无回复事实门禁通过，将旧 waiting 节点结构化为"
            "需人工审批的 Email follow_up；当前步骤未批准/排程/发送"
        ),
        actor="task_worker",
    )
    return after


_CADENCE_PROVIDER_RETRY_MARKER = "【跟进Provider自动重试】"
_CADENCE_PROVIDER_RETRY_MINUTES = (30, 120, 1440)


def _schedule_cadence_provider_retry(
    conn,
    *,
    task: dict,
    worker_id: str,
    run_id: str,
    error: str,
    retry_kind: str = "provider_error",
) -> dict | None:
    """Keep transient cadence/referral Provider failures automatic for three attempts.

    Cadence, referral first-contact, and Opportunity communication tasks retry
    30m -> 2h -> 24h before falling back to the existing human gate. No substitute
    copy is ever created.
    """
    is_cadence = _is_cadence_task(task) or retry_kind == "provider_content_policy"
    task_type = str(task.get("task_type") or "")
    is_referral = task_type == "referral_followup"
    is_opportunity = task_type in {
        "opportunity_clarify_need", "opportunity_follow_quote_sample",
        "opportunity_trial_feedback", "opportunity_resolve_terms",
        "opportunity_contact_followup",
    }
    if not is_cadence and not is_referral and not is_opportunity:
        return None
    note = str(task.get("note") or "")
    if retry_kind == "provider_content_policy":
        marker_name = (
            "【跟进Provider内容重试】" if is_cadence
            else ("【转介Provider内容重试】" if is_referral else "【商机Provider内容重试】")
        )
    else:
        marker_name = (
            _CADENCE_PROVIDER_RETRY_MARKER if is_cadence
            else ("【转介Provider自动重试】" if is_referral else "【商机Provider自动重试】")
        )
    # A verified 4192 identity-misclassification can have consumed older
    # bogus retry slots. Preserve its audit note, but do not count those
    # false attempts against future REAL Provider retries.
    from lanjing_legacy_followup_retry_reconcile import RESET_MARKER
    attempt = note.rsplit(RESET_MARKER,1)[-1].count(marker_name) + 1
    if attempt > len(_CADENCE_PROVIDER_RETRY_MINUTES):
        return None
    minutes = _CADENCE_PROVIDER_RETRY_MINUTES[attempt - 1]
    retry_at = (_now() + datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    issue_text = (
        "Provider跟进文案需要纠正"
        if retry_kind == "provider_content_policy"
        else "Provider暂不可用/失败"
    )
    marker = (
        f"{marker_name}第{attempt}次：{issue_text}；"
        f"{minutes}分钟后系统自动重试，不创建替代草稿、不批准、不发送。"
    )
    new_note = (note.rstrip() + "\n" + marker).strip()
    conn.execute(
        "UPDATE tasks SET note=?,next_worker_at=?,updated_at=? WHERE id=? AND claimed_by=?",
        (new_note, retry_at, now_str(), task["id"], worker_id),
    )
    NS.resolve_notification(conn, f"email-followup-ai:{task['id']}")
    NS.resolve_notification(conn, f"opportunity-wa-ai:{task['id']}")
    released = release_task(
        conn, task["id"], worker_id=worker_id, run_id=run_id, state="idle"
    )
    if not released:
        raise RuntimeError("task_changed_during_cadence_provider_retry")
    SV.log_change(
        conn, "tasks", task["id"], "processing_state", "claimed", "idle",
        reason=(
            f"General Task Worker：{'周期跟进' if is_cadence else ('转介首触达' if is_referral else '商机阶段沟通')} Provider 失败，第{attempt}次自动重试；"
            f"{minutes}分钟后继续，不转人工"
        ),
        actor="task_worker",
    )
    return {
        "executed": False,
        "action": "provider_retry_scheduled",
        "failure_kind": retry_kind,
        "retry_attempt": attempt,
        "next_worker_at": retry_at,
        "reason": str(error or "")[:500],
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _provider_review_wait_days(generated: dict) -> int | None:
    text = " ".join([
        str(generated.get("summary") or ""),
        " ".join(str(x) for x in (generated.get("risk_flags") or [])),
    ])
    has_wait_signal = bool(re.search(
        r"(?:自动回复|休假|假期|稍后(?:再)?联系|等待|联系窗口|out\s+of\s+office|holiday|on\s+leave|contact\s+window|wait\b)",
        text, re.I,
    ))
    if re.search(r"(?:两|2)\s*个?月|two\s+months?", text, re.I):
        return 60
    if re.search(r"(?:一|1)\s*个?月|one\s+month", text, re.I):
        return 30
    month = re.search(r"(?<!\d)(\d{1,2})\s*(?:个?月|months?)", text, re.I)
    if month and has_wait_signal:
        return max(7, min(90, int(month.group(1)) * 30))
    day = re.search(r"(?<!\d)(\d{1,3})\s*(?:天|days?)", text, re.I)
    if day and has_wait_signal:
        return max(7, min(90, int(day.group(1))))
    return 7 if has_wait_signal else None


def _defer_cadence_provider_review(
    conn,
    *,
    task: dict,
    generated: dict,
    worker_id: str,
    run_id: str,
    inferred_task_type: str | None = None,
) -> dict | None:
    """Convert a safe 'do not send now' Provider result into internal automation.

    Legacy no-reply follow-up Tasks predate customer-cadence-v2 metadata.  Once the
    deterministic classifier has already identified them as no_reply_followup, the
    same Provider no-send decision must converge to internal review instead of
    returning to an unanchored deferred loop.
    """
    is_followup_lane = (
        _is_cadence_task(task)
        or str(inferred_task_type or "") == "no_reply_followup"
    )
    if not is_followup_lane:
        return None
    if str(generated.get("status") or "") != "needs_review" or generated.get("outbox_id"):
        return None

    days = _provider_review_wait_days(generated)
    if days is None:
        return None
    due = (_now() + datetime.timedelta(days=days)).replace(
        hour=10, minute=0, second=0, microsecond=0
    ).strftime("%Y-%m-%d %H:%M")
    existing = conn.execute(
        """SELECT id,due_date FROM tasks
           WHERE source_task_id=? AND status='open' AND task_type='internal_review'
           ORDER BY id LIMIT 1""",
        (task["id"],),
    ).fetchone()
    summary = str(generated.get("summary") or "").strip()[:1200]
    risks = [str(x).strip() for x in (generated.get("risk_flags") or []) if str(x).strip()]
    if existing:
        next_task_id = existing["id"]
        due = str(existing["due_date"] or due)
    else:
        note = "\n".join([
            "【Provider自动延后复核】",
            f"来源周期待办：{task['id']}",
            f"Provider判断：{summary or '当前不宜继续生成客户外发'}",
            f"风险/原因：{'；'.join(risks[:5]) if risks else '当前缺少足够新增价值'}",
            f"{days}天后仅做内部复核；有新回复/新证据则重新判断，无新增价值则转低频维护。",
            "本任务 is_send=0；禁止自动批准、排程或发送。",
        ])
        next_task_id = C.add_structured_task(
            conn, IdGen(conn, "tasks", "TSK"), task["customer_id"],
            action="低频复核前内部检查：核对新回复、新项目/采购证据或新联系人；无新增价值则转低频维护",
            due_date=due, kind="waiting", priority="C", note=note,
            is_send=0, task_type="internal_review", trigger_type="due_at", trigger_at=due,
            requires_approval=False, auto_policy="low_frequency",
            policy={
                "on_reply": "analyze_reply",
                "on_no_reply": "low_frequency",
                "after_max_attempts": "low_frequency",
                "channel": "any",
                "allow_channel_switch": False,
                "requires_approval": False,
            },
            source_task_id=task["id"],
            source_event_id=task.get("source_event_id") or task.get("event_id"),
            next_worker_at=due,
        )
        if next_task_id:
            SV.log_change(
                conn, "tasks", next_task_id, "status", None, "open",
                reason="Provider判断当前不宜外发；自动转只读内部复核，不转人工",
                actor="task_worker",
            )
    if not next_task_id:
        raise RuntimeError("provider_review_defer_task_not_created")
    closed = _safe_mark_task_done(
        conn, task, worker_id=worker_id, run_id=run_id,
        reason=(
            f"Provider未生成安全外发正文；自动结束当前周期发送节点，"
            f"转内部复核 {next_task_id}（{due}）"
        ),
    )
    if not closed:
        raise RuntimeError("task_changed_during_provider_review_defer")
    return {
        "executed": True,
        "action": "provider_review_deferred",
        "next_task_id": next_task_id,
        "next_due_date": due,
        "defer_days": days,
        "created": False,
        "approved": False,
        "scheduled": False,
        "sent": False,
    }


def _draft_items(selected: list[dict], *, run_id: str) -> list[dict]:
    """Create approval-gated Email follow-up drafts only.

    Draft Mode never approves, schedules, sends, or completes the source Task.
    The existing email_followup_service performs a second independent gate check
    immediately before any Provider call / outbox write.
    """
    worker_id = f"general-task-draft-worker:{os.getpid()}"
    results = []
    import email_ai_provider as AIP
    import release_drain as DRAIN
    for item in selected:
        if DRAIN.holding("crm"):
            break
        conn = get_conn()
        claimed = False
        try:
            claimed = claim_task(
                conn, item["id"], worker_id=worker_id, run_id=run_id,
                allow_needs_human_recovery=_explicit_recovery_claim_allowed(item),
            )
            conn.commit()
            if not claimed:
                results.append({
                    **item,
                    "draft_mode": {
                        "executed": False,
                        "action": "claim_skipped",
                        "reason": "task_not_claimable",
                    },
                })
                continue

            # Re-read after claim. Do not trust the queue snapshot for a
            # Provider-producing operation.
            context = load_task_context(conn, item["id"])
            superseded = _retire_superseded_cadence_task(
                conn,
                context["task"],
                worker_id=worker_id,
                run_id=run_id,
            )
            if superseded:
                conn.commit()
                results.append({
                    **item,
                    "draft_mode": superseded,
                })
                continue
            classification = classify_task(context["task"])
            facts = evaluate_task_facts(context, classification)
            plan = plan_task_action(context, classification, facts)
            _persist_classification_audit(
                conn, item["id"], classification, run_id=run_id
            )

            draft_action = plan.get("action")
            if (
                draft_action not in {
                    "would_prepare_followup_draft",
                    "would_prepare_followup_whatsapp_draft",
                    "would_prepare_referral_draft",
                    "would_prepare_opportunity_followup_draft",
                    "would_prepare_commercial_execution",
                    "would_prepare_commercial_clarification",
                    "would_prepare_first_touch_draft",
                    "would_prepare_bounce_recovery_draft",
                    "would_prepare_bounce_recovery_whatsapp_draft",
                }
                or (
                    draft_action not in {
                        "would_prepare_bounce_recovery_draft",
                        "would_prepare_bounce_recovery_whatsapp_draft",
                    }
                    and not facts.get("may_prepare_draft")
                )
            ):
                release_state = (
                    "awaiting_approval"
                    if draft_action == "would_wait_for_approval"
                    or facts.get("awaiting_approval")
                    else "deferred"
                )
                release_task(
                    conn, item["id"], worker_id=worker_id, run_id=run_id,
                    state=release_state,
                )
                conn.commit()
                results.append({
                    **item,
                    **classification,
                    "facts": facts,
                    "context_refs": _context_refs(context),
                    "planned_action": plan,
                    "draft_mode": {
                        "executed": False,
                        "action": "draft_not_allowed",
                        "reason": plan.get("action"),
                    },
                })
                continue

            if draft_action == "would_prepare_followup_draft":
                current_task = context["task"]
                if current_task.get("kind") not in {"action", "follow_up"} or not bool(current_task.get("is_send")):
                    _activate_due_followup_for_draft(
                        conn,
                        task=current_task,
                        worker_id=worker_id,
                        run_id=run_id,
                    )

            # Persist classification audit and release SQLite write locks before
            # any Provider-backed generator call. The lease remains active.
            conn.commit()
            import email_ai_provider as _AIP_GATE
            if not _AIP_GATE.provider_enabled():
                release_task(
                    conn, item["id"], worker_id=worker_id, run_id=run_id,
                    state="provider_paused",
                )
                conn.commit()
                results.append({
                    **item,
                    **classification,
                    "facts": facts,
                    "context_refs": _context_refs(context),
                    "planned_action": plan,
                    "draft_mode": {
                        "executed": False,
                        "action": "provider_paused",
                        "reason": "Provider 已被操作员暂停；任务保持等待，恢复后继续",
                        "approved": False,
                        "scheduled": False,
                        "sent": False,
                    },
                })
                continue
            if draft_action == "would_prepare_first_touch_draft":
                generated = _generate_first_touch_draft(conn, item["id"])
            elif draft_action == "would_prepare_referral_draft":
                generated = _generate_referral_draft(conn, item["id"])
            elif draft_action == "would_prepare_opportunity_followup_draft":
                generated = _generate_opportunity_followup_draft(conn, item["id"])
            elif draft_action == "would_prepare_commercial_execution":
                generated = _generate_opportunity_commercial_draft(conn, item["id"])
            elif draft_action == "would_prepare_commercial_clarification":
                generated = _generate_opportunity_commercial_draft(
                    conn, item["id"], clarification=True
                )
            elif draft_action == "would_prepare_reply_routed_draft":
                generated = _generate_reply_routed_draft(conn, item["id"])
            elif draft_action == "would_prepare_bounce_recovery_draft":
                generated = _generate_bounce_recovery_draft(conn, item["id"])
            elif draft_action == "would_prepare_bounce_recovery_whatsapp_draft":
                generated = _generate_bounce_recovery_whatsapp_draft(
                    conn, item["id"]
                )
            elif draft_action == "would_prepare_followup_whatsapp_draft":
                generated = _generate_followup_whatsapp_draft(conn, item["id"])
            else:
                generated = _generate_followup_draft(conn, item["id"])
            outbox_id = generated.get("outbox_id")
            created = bool(
                generated.get("created_draft")
                if draft_action in {
                    "would_prepare_followup_draft",
                    "would_prepare_followup_whatsapp_draft",
                    "would_prepare_referral_draft",
                    "would_prepare_opportunity_followup_draft",
                    "would_prepare_commercial_execution",
                    "would_prepare_commercial_clarification",
                    "would_prepare_reply_routed_draft",
                    "would_prepare_bounce_recovery_draft",
                    "would_prepare_bounce_recovery_whatsapp_draft",
                }
                else generated.get("created")
            )
            status = str(generated.get("status") or "")
            blocker = generated.get("block_reason")
            if not blocker:
                blocker = generated.get("blocked")
            if status=="research_first":
                # The commercial decision changed the durable task into an
                # internal contact_research waiting node. Keep it open for the
                # existing research worker and do not turn it into a Provider
                # failure, a manual send escalation, or an immediate retry.
                release_task(conn,item["id"],worker_id=worker_id,run_id=run_id,
                             state="idle")
                conn.commit()
                results.append({
                    **item,**classification,"facts":facts,
                    "context_refs":_context_refs(context),"planned_action":plan,
                    "draft_mode":{
                        "executed":True,"action":"commercial_research_first",
                        "reason":blocker,"outbox_id":None,
                        "approved":False,"scheduled":False,"sent":False,
                    }})
                continue
            if generated.get("failure_kind")=="qev_dependency":
                parked=conn.execute("SELECT processing_state FROM tasks WHERE id=?",(item["id"],)).fetchone()
                release_task(conn,item["id"],worker_id=worker_id,run_id=run_id,state=parked[0] if parked else "needs_human")
                conn.commit()
                results.append({**item,**classification,"draft_mode":{"executed":True,"action":"wait_for_email_verification","reason":blocker,"provider_called":False,"approved":False,"scheduled":False,"sent":False}})
                continue
            if blocker == "generation_in_flight":
                release_task(conn, item["id"], worker_id=worker_id, run_id=run_id, state="idle")
                conn.commit()
                results.append({
                    **item, **classification, "facts": facts,
                    "context_refs": _context_refs(context), "planned_action": plan,
                    "draft_mode": {
                        "executed": False, "action": "generation_in_flight",
                        "reason": blocker, "provider_called": False,
                        "approved": False, "scheduled": False, "sent": False,
                    },
                })
                continue
            if str(blocker or "").startswith("qev_"):
                # Waiting for an independent verification worker is not a
                # WriterError and must not consume the Provider retry budget.
                # Always advance the anchor to avoid deferred->idle loops.
                import datetime as _dt
                next_at=(_dt.datetime.now(_dt.timezone(
                    _dt.timedelta(hours=8)))+
                    _dt.timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute("""UPDATE tasks
                    SET next_worker_at=?,worker_state='pending'
                    WHERE id=? AND claimed_by=?""",
                    (next_at,item["id"],worker_id))
                release_task(conn,item["id"],worker_id=worker_id,
                             run_id=run_id,state="deferred")
                conn.commit()
                results.append({
                    **item,**classification,"facts":facts,
                    "context_refs":_context_refs(context),"planned_action":plan,
                    "draft_mode":{"executed":True,
                                  "action":"wait_for_email_verification",
                                  "reason":blocker,
                                  "next_worker_at":next_at,
                                  "provider_called":False,
                                  "approved":False,"scheduled":False,"sent":False},
                })
                continue
            awaiting_capacity = (
                status == "approval_cap_reached"
                or str(blocker or "").startswith("approval_cap_reached")
            )

            if generated.get("failure_kind")=="provider_quota_wait" or blocker=="provider_quota_wait":
                raise AIP.ProviderQuotaError("provider_quota_wait")
            if generated.get("failure_kind") == "provider_error":
                retry = _schedule_cadence_provider_retry(
                    conn,
                    task=context["task"],
                    worker_id=worker_id,
                    run_id=run_id,
                    error=str(blocker or generated.get("error") or "provider_error"),
                )
                if retry:
                    conn.commit()
                    results.append({
                        **item,
                        **classification,
                        "facts": facts,
                        "context_refs": _context_refs(context),
                        "planned_action": plan,
                        "draft_mode": retry,
                    })
                    continue

            # A fixable copy defect must be rewritten, not cached forever.
            # Explicit risk-only eligibility does not override a real defer,
            # thread/identity gate or any other review requirement.
            import email_followup_service as EFS
            if (classification.get("inferred_task_type")=="no_reply_followup"
                    and EFS.followup_copy_repairable(generated)
                    and (generated.get("provider_payload") or {}).get("followup_decision") not in ("defer","research_first")):
                if EFS.followup_copy_repair_attempt(generated)<EFS.MAX_FOLLOWUP_COPY_REPAIRS:
                    retry=_schedule_cadence_provider_retry(
                        conn,task=context["task"],worker_id=worker_id,run_id=run_id,
                        error="Correctable follow-up copy: "+",".join(generated.get("risk_flags") or []),
                        retry_kind="provider_content_policy")
                    if retry:
                        conn.commit()
                        results.append({**item,**classification,"facts":facts,
                            "context_refs":_context_refs(context),"planned_action":plan,
                            "draft_mode":retry})
                        continue
                generated["requires_human"]=True
                blocker="followup_copy_repair_exhausted:"+",".join(generated.get("risk_flags") or [])

            review_defer = None if generated.get("requires_human") else _defer_cadence_provider_review(
                conn,
                task=context["task"],
                generated=generated,
                worker_id=worker_id,
                run_id=run_id,
                inferred_task_type=classification.get("inferred_task_type"),
            )
            if review_defer:
                conn.commit()
                results.append({
                    **item,
                    **classification,
                    "facts": facts,
                    "context_refs": _context_refs(context),
                    "planned_action": plan,
                    "draft_mode": review_defer,
                })
                continue

            generated_risks = [
                str(x).strip() for x in (generated.get("risk_flags") or [])
                if str(x).strip()
            ]
            content_policy_gap = (
                classification.get("inferred_task_type") == "no_reply_followup"
                and status == "needs_review"
                and not outbox_id
                and "missing_followup_body" in generated_risks
            )
            if content_policy_gap:
                content_retry = _schedule_cadence_provider_retry(
                    conn,
                    task=context["task"],
                    worker_id=worker_id,
                    run_id=run_id,
                    error=(
                        "Provider returned no follow-up body; normal unanswered cadence "
                        "does not require newly discovered value before drafting"
                    ),
                    retry_kind="provider_content_policy",
                )
                if content_retry:
                    conn.commit()
                    results.append({
                        **item,
                        **classification,
                        "facts": facts,
                        "context_refs": _context_refs(context),
                        "planned_action": plan,
                        "draft_mode": content_retry,
                    })
                    continue
                generated["requires_human"] = True
                blocker = blocker or "provider_followup_body_retry_exhausted"

            if outbox_id:
                channel = str(generated.get("channel") or "email").lower()
                table = "whatsapp_outbox" if channel == "whatsapp" else "email_outbox"
                outbox = conn.execute(
                    f"""SELECT id,status,approval_status,send_at_beijing
                        FROM {table} WHERE id=?""",
                    (outbox_id,),
                ).fetchone()
                if not outbox:
                    raise RuntimeError("draft_generation_outbox_missing")
                allowed_status = str(outbox["status"] or "") == "awaiting_approval"
                if (
                    draft_action in {
                        "would_prepare_commercial_execution",
                        "would_prepare_commercial_clarification",
                        "would_prepare_reply_routed_draft",
                    }
                    and generated.get("attachment_pending")
                    and str(outbox["status"] or "") == "draft"
                ):
                    allowed_status = True
                if (
                    not allowed_status
                    or str(outbox["approval_status"] or "") != "awaiting_approval"
                ):
                    raise RuntimeError("draft_mode_created_non_approval_gated_outbox")

            if (status=="needs_review" and not outbox_id
                    and classification.get("inferred_task_type")=="no_reply_followup"):
                # There is no unbounded automatic retry for an unexplained
                # review result. Make the reason visible and stop the stale
                # deferred->idle loop while retaining the generation audit.
                generated["requires_human"]=True
                blocker=blocker or ("followup_review_required:"+
                                    ",".join(generated_risks or ["unspecified"]))
                conn.execute("UPDATE tasks SET next_worker_at=NULL WHERE id=? AND claimed_by=?",
                             (item["id"],worker_id))
                NS.upsert_notification(conn,dedupe_key=f"email-followup-ai:{item['id']}",
                    kind="agent_ai_failure",severity="warning",
                    title="跟进邮件需要复核",
                    body=f"待办 {item['id']}：{str(blocker)[:500]}。未生成或发送邮件。",
                    customer_id=item.get("customer_id"))
                SV.log_change(conn,"tasks",item["id"],"processing_state","claimed","needs_human",
                              reason=str(blocker)[:500],actor="task_worker")

            permanent_time_gate = blocker == "ambiguous_due_time"
            if permanent_time_gate:
                # A legacy/date-only send task cannot become safe merely by waiting.
                # Clear the stale retry anchor so state-watchdog cannot release it
                # every cycle into a deferred/idle loop.
                conn.execute(
                    "UPDATE tasks SET next_worker_at=NULL WHERE id=? AND claimed_by=?",
                    (item["id"], worker_id),
                )
            release_task(
                conn, item["id"], worker_id=worker_id, run_id=run_id,
                state=(
                    "awaiting_approval"
                    if outbox_id
                    else (
                        "awaiting_capacity"
                        if awaiting_capacity
                        else (
                            "needs_human"
                            if (
                                permanent_time_gate
                                or generated.get("provider_failure_persisted")
                                or generated.get("requires_human")
                            )
                            else "deferred"
                        )
                    )
                ),
            )
            conn.commit()
            results.append({
                **item,
                **classification,
                "facts": facts,
                "context_refs": _context_refs(context),
                "planned_action": plan,
                "draft_mode": {
                    "executed": bool(outbox_id),
                    "action": (
                        "created_attachment_pending_draft"
                        if outbox_id and generated.get("attachment_pending") and created
                        else (
                            "reused_attachment_pending_draft"
                            if outbox_id and generated.get("attachment_pending")
                            else (
                                "created_awaiting_approval_draft"
                                if created
                                else ("reused_awaiting_approval_draft" if outbox_id else "draft_blocked")
                            )
                        )
                    ),
                    "outbox_id": outbox_id,
                    "generation_status": status,
                    "block_reason": blocker,
                    "failure_kind": generated.get("failure_kind"),
                    "channel": generated.get("channel") or "email",
                    "candidate_id": generated.get("candidate_id"),
                    "fallback_contact_id": generated.get("fallback_contact_id"),
                    "missing_prices": generated.get("missing_prices") or [],
                    "missing_price_policy": generated.get("missing_price_policy"),
                    "attachment_pending": bool(generated.get("attachment_pending")),
                    "created": created,
                    "approved": False,
                    "scheduled": False,
                    "sent": False,
                },
            })
        except AIP.ProviderQuotaError:
            conn.rollback()
            if claimed:
                release_task(conn,item["id"],worker_id=worker_id,run_id=run_id,state=item.get("processing_state") or "idle")
                conn.commit()
            results.append({**item,"draft_mode":{"executed":False,"action":"provider_quota_wait","approved":False,"scheduled":False,"sent":False}})
            break
        except Exception as exc:
            conn.rollback()
            if claimed:
                try:
                    release_task(
                        conn, item["id"], worker_id=worker_id, run_id=run_id,
                        state="error",
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
            results.append({
                **item,
                "draft_mode": {
                    "executed": False,
                    "action": "error",
                    "reason": str(exc),
                    "approved": False,
                    "scheduled": False,
                    "sent": False,
                },
            })
        finally:
            conn.close()
    return results


def process_batch(
    limit: int = AUTO_BATCH_LIMIT,
    *,
    mode: str = "shadow",
    draft_scope: str = "all",
) -> dict:
    """Process a batch in Shadow, Safe Write, or approval-gated Draft mode.

    ``draft_scope='existing_customer'`` is used by the background Orchestrator so
    it may prepare due follow-up/recovery drafts while leaving prospect first-touch
    ownership with the dedicated Prospect Worker.
    """
    requested = max(1, min(int(limit or AUTO_BATCH_LIMIT), 50))
    effective_mode = str(mode or "shadow").strip().lower()
    if effective_mode not in {"shadow", "safe_write", "draft"}:
        raise ValueError("General Task Worker mode must be shadow, safe_write, or draft")
    if draft_scope not in {"all", "existing_customer"}:
        raise ValueError("draft_scope must be all or existing_customer")
    import email_ai_provider as AIP
    if effective_mode=="draft" and AIP.quota_wait_state("generate_customer_followup_v1"):
        return {"ok":True,"mode":"draft","selected":0,"items":[],
                "action":"provider_quota_wait","summary":{"drafts_prepared":0,"draft_candidates":0,
                "would_approve":0,"would_schedule":0,"would_send":0}}
    if not _process_lock.acquire(blocking=False):
        return {
            "ok": False,
            "busy": True,
            "mode": effective_mode,
            "selected": 0,
            "items": [],
        }
    try:
        run_id = (
            {
                "shadow": "shadow-",
                "safe_write": "safe-",
                "draft": "draft-",
            }[effective_mode]
            + uuid.uuid4().hex[:12]
        )
        duplicate_cleanup = {
            "detected_groups": 0,
            "closed_count": 0,
            "skipped_count": 0,
            "closed": [],
            "skipped": [],
        }
        fulfilled_cleanup = {
            "detected_count": 0,
            "closed_count": 0,
            "skipped_count": 0,
            "closed": [],
            "skipped": [],
        }
        if effective_mode == "safe_write":
            cleanup_conn = get_conn()
            try:
                duplicate_cleanup = close_strict_duplicate_tasks(
                    cleanup_conn, run_id=run_id
                )
                fulfilled_cleanup = close_fulfilled_tasks(
                    cleanup_conn, run_id=run_id
                )
                cleanup_conn.commit()
            except Exception:
                cleanup_conn.rollback()
                raise
            finally:
                cleanup_conn.close()
        legacy_retry_recovery={"ok":True,"recovered":[],"sent":False,
                               "approved":False,"scheduled":False}
        if effective_mode=="draft" and draft_scope=="existing_customer":
            import lanjing_legacy_followup_retry_reconcile as LEGACY_RETRY
            with closing(get_conn()) as recovery_conn:
                legacy_retry_recovery=LEGACY_RETRY.reconcile(
                    recovery_conn,now=_now(),limit=min(requested,12))
                recovery_conn.commit()
        snap = queue_snapshot(limit=1000)
        due_items = [
            x for x in snap["items"]
            if x["queue"] in {"auto_due", "stale"}
        ]
        safe_write_candidates = None
        draft_candidates = None
        skipped_non_safe = 0
        if effective_mode == "shadow":
            selected = _shadow_items(due_items[:requested])
        elif effective_mode == "safe_write":
            # Do not let draft-only / human-only overdue tasks occupy every
            # batch forever. Plan the due queue first, then execute only the
            # deterministic Safe Write allowlist.
            planned = _shadow_items(due_items)
            safe_write_candidates = [
                x for x in planned
                if (x.get("planned_action") or {}).get("action")
                in SAFE_WRITE_ACTIONS
            ]
            skipped_non_safe = len(planned) - len(safe_write_candidates)
            selected = _safe_write_items(
                safe_write_candidates[:requested], run_id=run_id
            )
        else:
            # Draft Mode plans the full due queue first so unrelated overdue tasks
            # cannot occupy every batch. Cadence tasks are prioritized explicitly.
            draft_candidates = _draft_candidates(due_items, scope=draft_scope)
            with closing(get_conn()) as budget_conn:
                if ABS.CONFIG.enabled(budget_conn):
                    def has_owner_slot(item):
                        action=str((item.get("planned_action") or {}).get("action") or "")
                        channel="whatsapp" if "whatsapp" in action else "email"
                        if action=="would_prepare_opportunity_followup_draft":
                            # Opportunity lane can resolve either accepted channel.
                            return any(ABS.check(budget_conn,k,customer_id=item["customer_id"])["allowed"] for k in ("email","whatsapp"))
                        return ABS.check(budget_conn,channel,customer_id=item["customer_id"])["allowed"]
                    draft_candidates=[x for x in draft_candidates if has_owner_slot(x)]
            selected = _draft_items(draft_candidates[:requested], run_id=run_id)
        executed = sum(
            1 for x in selected if (x.get("safe_write") or {}).get("executed")
        )
        drafts = sum(
            1 for x in selected if (x.get("draft_mode") or {}).get("executed")
        )
        return {
            "ok": True,
            "busy": False,
            "run_id": run_id,
            "mode": effective_mode,
            "rule_version": RULE_VERSION,
            "selected": len(selected),
            "items": selected,
            "duplicate_cleanup": duplicate_cleanup,
            "fulfilled_cleanup": fulfilled_cleanup,
            "legacy_retry_recovery":legacy_retry_recovery,
            "summary": {
                "legacy_false_retries_recovered":len(
                    legacy_retry_recovery["recovered"]),
                "would_process": len(selected) if effective_mode == "shadow" else 0,
                "safe_writes_executed": executed,
                "safe_write_candidates": len(safe_write_candidates or []),
                "draft_candidates": len(draft_candidates or []),
                "skipped_non_safe_due": skipped_non_safe,
                "duplicate_tasks_closed": duplicate_cleanup["closed_count"],
                "duplicate_tasks_skipped": duplicate_cleanup["skipped_count"],
                "fulfilled_tasks_closed": fulfilled_cleanup["closed_count"],
                "fulfilled_tasks_skipped": fulfilled_cleanup["skipped_count"],
                "drafts_prepared": drafts,
                "would_modify_business_data": 0 if effective_mode == "shadow" else None,
                "would_create_draft": 0 if effective_mode != "shadow" else 0,
                "would_approve": 0,
                "would_schedule": 0,
                "would_send": 0,
            },
        }
    finally:
        _process_lock.release()


def service_status() -> dict[str, Any]:
    return {
        "enabled": AUTO_BACKGROUND_ENABLED,
        "mode": WORKER_MODE,
        "interval_seconds": AUTO_INTERVAL_SECONDS,
        "batch_limit": AUTO_BATCH_LIMIT,
        "lease_seconds": LEASE_SECONDS,
        "rule_version": RULE_VERSION,
        "supported_modes": ["shadow", "safe_write", "draft"],
        "background_mode": os.getenv("CRM_TASK_WORK_ORCHESTRATOR_MODE", "shadow").strip().lower(),
        "shadow_only": False,
        "draft_capability": "email_followup_and_prospect_first_touch_awaiting_approval_only",
        "approval_or_send_capability": False,
    }
