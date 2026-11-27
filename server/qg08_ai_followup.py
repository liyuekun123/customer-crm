"""QG-08: turn grounded AI commercial advice into bounded *research*, not sales.

Read-only queue routing. All real contact/application research is still owned by
the existing Agent Worker with its two-attempt cap and evidence safeguards.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter

import qg07_commercial_review as QG07
import qg03_development_readiness as READINESS

VERSION="qg08-ai-action-routing-v2"
RESEARCH_COOLDOWN_HOURS=2
NEGATIVE_REVIEW_DAYS=7
FOLLOWUP_STATES={"category_review","review_triage","review"}
AI_RESEARCH_ACTIONS={
    "category_worth_researching":"补充独立的官网应用/产品类别证据与采购角色，不得将类别关联视为牌号采购",
    "needs_official_contact":"复核官网同域商务或采购转介渠道，核对第三方邮箱与公司主体关联",
    "needs_application_proof":"验证真实下游应用、配混生产或分销业务，不推断具体牌号采购",
}


def _parse(value):
    try:return dt.datetime.fromisoformat(str(value or "")[:19])
    except ValueError:return None


def decision(conn,prospect,base_state,*,now=None):
    """Return a reversible next-action projection, never mutate a prospect."""
    # Late import avoids Agent -> QG08 -> QG07AI -> Agent module cycle.
    import qg07_ai_review as QG07AI
    now=now or dt.datetime.now()
    cid=str(prospect.get("id") or "")
    original={"state":base_state,"research_only":False,"priority":0,
              "next_action":None,"evidence_hash":None,"source":"existing_agent_gate"}
    if (not cid or prospect.get("discovery_status") not in {"discovered","qualified"}
        or prospect.get("crm_customer_id")):
        return original
    if not QG07AI._table(conn):
        return original
    try:check=QG07.preflight(conn,cid)
    except ValueError:return original
    if check.get("identity_repair_required"):
        return original
    if check["latest_review_current"]:
        # Explicit user instructions beat the automatic model recommendation.
        latest=check["latest_review"]
        if latest and latest["decision"]=="not_priority_now":
            at=_parse(latest.get("created_at"))
            if at and now-at<dt.timedelta(days=NEGATIVE_REVIEW_DAYS):
                return {**original,"state":"review",
                        "source":"human_temporary_pause",
                        "next_action":"人工选择暂不优先；7日后可按现有研究资格重新评估"}
        return {**original,"source":"human_override"}
    ai=QG07AI.lookup(conn,cid,check["review_hash"])
    if not ai or ai.get("status") not in {"completed","needs_human"}:
        return original
    if ai.get("status")=="needs_human":
        return {**original,"source":"ai_uncertain_human_review",
                "next_action":"AI证据不足或冲突，需复核，不改变现有研究权限"}
    refs=ai.get("evidence_refs") or []
    confidence=float(ai.get("confidence") or 0)
    action=ai.get("decision")
    if not refs or confidence<0.78:
        return original
    common={"evidence_hash":check["review_hash"],"confidence":confidence,
            "ai_decision":action,"source":"qg07b_grounded_auto"}
    if action=="not_priority_now" and confidence>=0.90:
        at=_parse(ai.get("finished_at"))
        if at and now-at<dt.timedelta(days=NEGATIVE_REVIEW_DAYS):
            if base_state in {"contacts","deep_research","review_triage",
                              "recommended","gateway"}:
                return {**original,**common,"state":"review",
                        "source":"qg08_temporary_negative_cooldown",
                        "next_action":"官方证据不支持目标买家，7日内降低研究优先级；证据变化即可复评"}
        return original
    if action not in AI_RESEARCH_ACTIONS:
        return original
    if prospect.get("category_evidence_handoff") and base_state in {
        "category_review","category_evidence_wait"
    }:
        # An independently verified official business channel has already
        # satisfied the contact-search objective. A prior AI suggestion must
        # not turn it back into a second general website/contact crawl; the
        # CRM's product-category evidence lane or formal human review owns it.
        return {**original,**common,
                "next_action":(
                    "已具备官网类别证据，按现有人工商业资格审核"
                    if base_state=="category_review" else
                    "已有可信官网业务联系人；由CRM自主类别证据引擎补齐产品应用"
                )}
    # Existing Agent states recommended/gateway are unchanged: outbound and
    # exact-grade promotion use their own independent preflight gates.
    if base_state not in FOLLOWUP_STATES:
        return {**original,**common,"next_action":AI_RESEARCH_ACTIONS[action]}
    attempts=int(prospect.get("contact_research_attempts") or 0)
    if attempts>=2:
        return {**original,**common,"next_action":"研究次数已用尽；保留AI建议，不自动追加调查"}
    if not prospect.get("website") or check["official_page_count"]==0:
        return original
    last=_parse(prospect.get("last_contact_research_at"))
    if last and now-last<dt.timedelta(hours=RESEARCH_COOLDOWN_HOURS):
        return {**original,**common,"next_action":"等待2小时研究冷却，之后仍须符合正常Agent限制"}
    return {**original,**common,"state":"deep_research",
            "research_only":True,"priority":30,
            "source":"qg08_bounded_ai_research",
            "next_action":AI_RESEARCH_ACTIONS[action]}


def plan(conn,prospects,*,now=None):
    for p in prospects:
        stage=decision(conn,p,p.get("agent_state"),now=now)
        p["agent_state"]=stage["state"]
        p["qg08_followup"]=stage
    return prospects


def recheck_research(conn,cid,expected_hash):
    row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
    if not row:return False
    p=dict(row)
    # The snapshot used to enqueue this work may have predated an accepted
    # company-domain business email. Recheck the CURRENT official channel
    # before executing a previously authorized contact-search retry.
    gate=READINESS.candidate(conn,p)
    if (p.get("buyer_fit") in {"target_buyer","distributor_buyer"}
            and gate["identity_verified"] and gate["country_confirmed"]
            and gate["official_contacts"] and not gate["explicit_grade_codes"]):
        return False
    # Category review remains the existing guarded alternative to a generic
    # product-grade automatic promotion, no new sales entitlement.
    # Re-evaluate positive AI entitlement independently of a potentially stale
    # queue snapshot; this is only a RESEARCH permission.
    stage=decision(conn,p,"category_review")
    return bool(stage.get("research_only") and
                stage.get("evidence_hash")==expected_hash)


def report(conn,*,now=None):
    now=now or dt.datetime.now()
    rows=[dict(x) for x in conn.execute(
        """SELECT id,company_name,domain,website,discovery_status,crm_customer_id,
                  contact_research_attempts,last_contact_research_at
           FROM prospect_candidates
           WHERE discovery_status IN ('discovered','qualified')
           ORDER BY review_priority DESC LIMIT 100""")]
    items=[]
    counter=Counter()
    for row in rows:
        # This report only represents actionable AI suggestions; the Agent
        # queue is the authoritative state of actual prospect research stages.
        suggestion=decision(conn,row,"category_review",now=now)
        if suggestion["source"]=="existing_agent_gate":continue
        counter[suggestion["source"]]+=1
        items.append({
            "id":row["id"],"name":row["company_name"],
            "ai_decision":suggestion.get("ai_decision"),
            "recommended_action":suggestion.get("next_action"),
            "research_ready":bool(suggestion["research_only"]),
            "attempts":int(row.get("contact_research_attempts") or 0),
            "confidence":suggestion.get("confidence"),
        })
    # Agent Work is the source of truth for completed research: an AI
    # classification or queue assignment is not itself an executed task.
    events=[]
    for run in conn.execute(
        """SELECT id,finished_at,result_json FROM agent_work_runs
           WHERE status IN ('completed','completed_with_errors')
           ORDER BY finished_at DESC,id DESC LIMIT 80"""
    ):
        try:payload=json.loads(run["result_json"] or "{}")
        except (ValueError,TypeError):continue
        for result in payload.get("results") or []:
            item=result.get("item") or {}
            if not item.get("qg08_research_only"):continue
            events.append({
                "agent_run_id":run["id"],"finished_at":run["finished_at"],
                "candidate_id":item.get("source_ref"),
                "company_name":item.get("company_name"),
                "status":result.get("status"),
                "research_status":(result.get("research") or {}).get("state_after"),
                "created_outbound":bool(result.get("created_outbox")),
            })
    return {"ok":True,"version":VERSION,
            "grounded_actions":len(items),
            "potential_extra_research":sum(int(x["research_ready"]) for x in items),
            "human_required":counter["ai_uncertain_human_review"],
            "cooldown":counter["qg08_temporary_negative_cooldown"],
            "research_executions":len(events),
            "research_completed":sum(int(x["status"]=="researched") for x in events),
            "research_events":events[:8],
            "items":items[:15],
            "safety":{"no_outbound":True,"no_promotion":True,
                      "normal_research_limit_unchanged":True,
                      "temporary_suppression_only":True}}
